"""API lưu trữ và truy vấn ảnh viễn thám: GeoTIFF -> COG -> MinIO + metadata PostGIS."""
import os, re, shutil, tempfile, time
import datetime as dt
from contextlib import asynccontextmanager
from pathlib import Path
 
import numpy as np
import psycopg
import rasterio
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.staticfiles import StaticFiles
from minio import Minio
from psycopg.rows import dict_row
from rasterio.warp import transform_bounds
from rio_cogeo.cogeo import cog_translate, cog_validate
from rio_cogeo.profiles import cog_profiles
 
DB_URL = os.getenv("DATABASE_URL", "postgresql://rs:rs_pass@localhost:5432/remote_sensing")
BUCKET = os.getenv("MINIO_BUCKET", "remote-sensing")
AK, SK = os.getenv("MINIO_ACCESS_KEY", "minioadmin"), os.getenv("MINIO_SECRET_KEY", "minioadmin123")
store = Minio(os.getenv("MINIO_ENDPOINT", "localhost:9000"), AK, SK, secure=False)
# client riêng (khai báo region để không gọi mạng) dùng ký URL tải về cho trình duyệt
public = Minio(os.getenv("MINIO_PUBLIC_ENDPOINT", "localhost:9000"), AK, SK, secure=False, region="us-east-1")
KINDS = {"observed", "forecast", "simulated"}
STATS = {"min", "max", "mean"}
 
 
@asynccontextmanager
async def lifespan(app):
    for _ in range(30):  # chờ MinIO khởi động
        try:
            if not store.bucket_exists(BUCKET):
                store.make_bucket(BUCKET)
            break
        except Exception:
            time.sleep(2)
    yield
 
 
app = FastAPI(title="Kho dữ liệu ảnh viễn thám TP.HCM", lifespan=lifespan)
 
 
def db(autocommit=False):
    return psycopg.connect(DB_URL, row_factory=dict_row, autocommit=autocommit)
 
 
def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)
 
 
@app.post("/api/upload")
def upload(file: UploadFile = File(...), product_code: str = Form(...), data_kind: str = Form("observed"),
           acq_date: dt.date = Form(...), satellite: str = Form("unknown"), source: str = Form("GEE"),
           model_name: str = Form("")):
    """Nhận GeoTIFF, đọc metadata, chuyển COG, đẩy lên MinIO, ghi metadata vào PostGIS."""
    if data_kind not in KINDS:
        raise HTTPException(400, f"data_kind phải thuộc {sorted(KINDS)}")
    with tempfile.TemporaryDirectory() as tmp:
        src_path = Path(tmp) / "src.tif"
        with open(src_path, "wb") as f:
            shutil.copyfileobj(file.file, f)
        try:
            with rasterio.open(src_path) as src:
                if src.crs is None:
                    raise HTTPException(400, "File không có hệ tọa độ (CRS)")
                minx, miny, maxx, maxy = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
                h, w = src.height, src.width
                k = max(1, max(h, w) // 2000)  # giảm mẫu để tính thống kê nhanh với ảnh lớn
                arr = src.read(1, masked=True, out_shape=(max(1, h // k), max(1, w // k))).astype("float64")
                arr = np.ma.masked_invalid(np.ma.masked_equal(arr, -9999))
                valid = arr.compressed()
                if valid.size == 0:
                    raise HTTPException(400, "Ảnh không có pixel hợp lệ")
                stats = (float(valid.min()), float(valid.max()), float(valid.mean()), float(valid.std()))
                crs, res = src.crs.to_string(), float(abs(src.res[0]))
        except rasterio.errors.RasterioIOError:
            raise HTTPException(400, "Không đọc được file GeoTIFF")
 
        up_path, is_cog = src_path, cog_validate(str(src_path))[0]
        if not is_cog:
            up_path = Path(tmp) / "cog.tif"
            cog_translate(str(src_path), str(up_path), cog_profiles.get("deflate"), in_memory=False, quiet=True)
        name = safe(file.filename or "image.tif")
        key = f"{safe(satellite)}/{acq_date.year}/{product_code}/{data_kind}/{acq_date}_{name}"
        store.fput_object(BUCKET, key, str(up_path), content_type="image/tiff")
        size = up_path.stat().st_size
 
    try:
        with db() as conn:
            row = conn.execute(
                """INSERT INTO raster_assets (product_code, data_kind, source, model_name, satellite, acq_date,
                     crs, resolution, width, height, bbox, s3_bucket, s3_key, size_bytes, is_cog,
                     stat_min, stat_max, stat_mean, stat_std)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, ST_MakeEnvelope(%s,%s,%s,%s,4326), %s,%s,%s,%s,%s,%s,%s,%s)
                   RETURNING id""",
                (product_code, data_kind, source, model_name or None, satellite, acq_date, crs, res, w, h,
                 minx, miny, maxx, maxy, BUCKET, key, size, True, *stats)).fetchone()
    except psycopg.errors.ForeignKeyViolation:
        store.remove_object(BUCKET, key)
        raise HTTPException(400, f"Chưa có sản phẩm '{product_code}' trong bảng dim_product")
    return {"id": row["id"], "s3_key": key, "converted_to_cog": not is_cog,
            "bbox": [minx, miny, maxx, maxy], "stats": dict(zip(["min", "max", "mean", "std"], stats))}
 
 
@app.get("/api/assets")
def search(product: str | None = None, data_kind: str | None = None,
           date_from: dt.date | None = None, date_to: dt.date | None = None,
           bbox: str | None = None, lon: float | None = None, lat: float | None = None,
           area_code: str | None = None, min_value: float | None = None, value_stat: str = "max",
           limit: int = 100):
    """Tìm theo thời gian, vùng, tọa độ, loại chỉ số, loại dữ liệu và ngưỡng giá trị (vd TVDI > 0,7)."""
    if value_stat not in STATS:
        raise HTTPException(400, "value_stat phải là min, max hoặc mean")
    w, a = ["TRUE"], {"limit": min(limit, 1000)}
    if product:   w.append("product_code = %(product)s"); a["product"] = product
    if data_kind: w.append("data_kind = %(kind)s");       a["kind"] = data_kind
    if date_from: w.append("acq_date >= %(d1)s");         a["d1"] = date_from
    if date_to:   w.append("acq_date <= %(d2)s");         a["d2"] = date_to
    if min_value is not None: w.append(f"stat_{value_stat} > %(minv)s"); a["minv"] = min_value
    if bbox:
        try:
            x1, y1, x2, y2 = [float(v) for v in bbox.split(",")]
        except ValueError:
            raise HTTPException(400, "bbox dạng minLon,minLat,maxLon,maxLat")
        w.append("ST_Intersects(bbox, ST_MakeEnvelope(%(x1)s,%(y1)s,%(x2)s,%(y2)s,4326))")
        a.update(x1=x1, y1=y1, x2=x2, y2=y2)
    if lon is not None and lat is not None:
        w.append("ST_Intersects(bbox, ST_SetSRID(ST_Point(%(lon)s,%(lat)s),4326))"); a.update(lon=lon, lat=lat)
    if area_code:
        w.append("EXISTS (SELECT 1 FROM admin_units u WHERE u.code=%(area)s AND ST_Intersects(u.geom, bbox))")
        a["area"] = area_code
    sql = f"""SELECT id, product_code, data_kind, source, model_name, satellite, acq_date, crs, is_cog,
                     size_bytes, stat_min, stat_max, stat_mean, stat_std, s3_key,
                     ST_AsGeoJSON(bbox)::json AS bbox
              FROM raster_assets WHERE {' AND '.join(w)} ORDER BY acq_date DESC LIMIT %(limit)s"""
    t = time.perf_counter()
    with db() as conn:
        rows = conn.execute(sql, a).fetchall()
    return {"count": len(rows), "elapsed_ms": round((time.perf_counter() - t) * 1000, 2), "items": rows}
 
 
@app.get("/api/assets/{asset_id}/url")
def download_url(asset_id: int):
    with db() as conn:
        row = conn.execute("SELECT s3_key FROM raster_assets WHERE id=%s", (asset_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Không tìm thấy ảnh")
    return {"url": public.presigned_get_object(BUCKET, row["s3_key"], expires=dt.timedelta(hours=1))}
 
 
@app.get("/api/timeseries")
def timeseries(product: str, date_from: dt.date | None = None, date_to: dt.date | None = None):
    """Giá trị trung bình theo tháng, tách riêng hiện trạng / dự báo / giả lập."""
    with db() as conn:
        rows = conn.execute(
            """SELECT data_kind, date_trunc('month', acq_date)::date AS month,
                      avg(stat_mean) AS mean, count(*) AS n
               FROM raster_assets
               WHERE product_code=%s AND acq_date >= COALESCE(%s, DATE '1900-01-01')
                 AND acq_date <= COALESCE(%s, DATE '2999-12-31')
               GROUP BY 1,2 ORDER BY 2""", (product, date_from, date_to)).fetchall()
    return rows
 
 
@app.get("/api/stats")
def stats():
    with db() as conn:
        return conn.execute(
            """SELECT product_code, data_kind, count(*) AS n, coalesce(sum(size_bytes),0) AS bytes,
                      min(acq_date) AS first_date, max(acq_date) AS last_date
               FROM raster_assets GROUP BY 1,2 ORDER BY 1,2""").fetchall()
 
 
# ---- Công cụ đánh giá hiệu năng (spatial index có/không) ----
@app.post("/api/dev/seed")
def seed(n: int = 100000):
    """Sinh n bản ghi metadata giả (không có file) để đo hiệu năng."""
    with db() as conn:
        conn.execute(
            """INSERT INTO raster_assets (product_code, data_kind, source, satellite, acq_date, bbox,
                   s3_bucket, s3_key, size_bytes, stat_min, stat_max, stat_mean, stat_std)
               SELECT (ARRAY['LST','NDVI','TVDI'])[1+floor(random()*3)::int],
                      (ARRAY['observed','forecast','simulated'])[1+floor(random()*3)::int]::data_kind,
                      'benchmark-seed', 'Landsat8', DATE '2017-01-01' + (random()*3500)::int,
                      ST_MakeEnvelope(x, y, x+0.05, y+0.05, 4326), 'none', 'seed/'||g, 0,
                      0, random(), random()/2, 0.1
               FROM (SELECT g, 106.0+random()*1.5 AS x, 10.0+random()*1.5 AS y
                     FROM generate_series(1, %s) g) t""", (n,))
    return {"inserted": n}
 
 
@app.delete("/api/dev/seed")
def clear_seed():
    with db() as conn:
        conn.execute("DELETE FROM raster_assets WHERE source='benchmark-seed'")
    return {"ok": True}
 
 
@app.get("/api/benchmark")
def benchmark(repeat: int = 5):
    """So sánh thời gian truy vấn không gian + ngưỡng khi bật/tắt dùng chỉ mục."""
    q = """SELECT count(*) AS c FROM raster_assets
           WHERE ST_Intersects(bbox, ST_MakeEnvelope(106.6,10.7,106.75,10.85,4326)) AND stat_max > 0.7"""
 
    def run(conn):
        best, c = None, 0
        for _ in range(max(1, repeat)):
            t = time.perf_counter()
            c = conn.execute(q).fetchone()["c"]
            ms = (time.perf_counter() - t) * 1000
            best = ms if best is None else min(best, ms)
        return round(best, 2), c
 
    with db(autocommit=True) as conn:
        total = conn.execute("SELECT count(*) AS c FROM raster_assets").fetchone()["c"]
        with_idx, c = run(conn)
        conn.execute("SET enable_indexscan=off")
        conn.execute("SET enable_bitmapscan=off")
        conn.execute("SET enable_indexonlyscan=off")
        try:
            without_idx, _ = run(conn)
        finally:
            conn.execute("RESET ALL")
    return {"total_rows": total, "result_count": c, "with_index_ms": with_idx, "without_index_ms": without_idx,
            "speedup": round(without_idx / with_idx, 1) if with_idx else None}
 
 
import extra
extra.install(app, db, store, BUCKET)
 
FRONT = Path(os.getenv("FRONTEND_DIR", "/app/frontend"))
if FRONT.exists():
    app.mount("/", StaticFiles(directory=FRONT, html=True), name="web")