"""Bổ sung: đăng nhập admin (kèm đăng nhập không mật khẩu qua email giảng viên), ranh giới phường, thống kê theo phường, API cho bản đồ."""
import os, hmac, hashlib, base64, json, time, tempfile
import numpy as np, rasterio
from rasterio.mask import mask as rmask
from rasterio.warp import transform_geom
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

SECRET = os.getenv("APP_SECRET", "doi-chuoi-bi-mat-nay")
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASSWORD", "admin123")
TEACHER_EMAIL = os.getenv("TEACHER_EMAIL", "dttnga_cntt@hcmunre.edu.vn")


def _sign(p):
    return hmac.new(SECRET.encode(), p.encode(), hashlib.sha256).hexdigest()


def make_token(user):
    p = f"{user}|{int(time.time()) + 8 * 3600}"
    return base64.urlsafe_b64encode(p.encode()).decode() + "." + _sign(p)


def check_token(tok):
    try:
        b, sig = tok.split(".")
        p = base64.urlsafe_b64decode(b.encode()).decode()
        return hmac.compare_digest(sig, _sign(p)) and int(p.split("|")[1]) > time.time()
    except Exception:
        return False


def install(app, db, store, bucket):
    router = APIRouter()

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # Người dùng thường chỉ được xem (GET). Mọi thao tác ghi/xóa/tải lên cần token admin.
        if request.url.path.startswith("/api/") and request.url.path != "/api/login" \
                and request.method not in ("GET", "HEAD", "OPTIONS"):
            tok = request.headers.get("authorization", "").replace("Bearer ", "")
            if not check_token(tok):
                return JSONResponse({"detail": "Cần đăng nhập quản trị"}, status_code=401)
        return await call_next(request)

    def ensure():
        with db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS ward_stats (
                ward_code text, year int, data_kind text,
                lst double precision, ndvi double precision, tvdi double precision,
                PRIMARY KEY (ward_code, year, data_kind))""")

    @router.post("/api/login")
    def login(body: dict):
        u = str(body.get("username", "")).strip()
        p = str(body.get("password", ""))
        # Cho phép email giảng viên đăng nhập thẳng không cần mật khẩu
        if hmac.compare_digest(u.lower().encode(), TEACHER_EMAIL.lower().encode()):
            return {"token": make_token(u), "role": "admin"}
        # Tài khoản quản trị của nhóm vẫn kiểm tra mật khẩu
        if hmac.compare_digest(u.encode(), ADMIN_USER.encode()) and hmac.compare_digest(p.encode(), ADMIN_PASS.encode()):
            return {"token": make_token(ADMIN_USER), "role": "admin"}
        raise HTTPException(401, "Sai tên đăng nhập hoặc mật khẩu")

    @router.post("/api/admin/wards")
    def upload_wards(file: UploadFile = File(...), code_field: str = Form("code"), name_field: str = Form("name")):
        gj = json.load(file.file)
        with db() as c:
            c.execute("DELETE FROM admin_units WHERE level='ward'")
            for i, f in enumerate(gj["features"]):
                pr = f.get("properties") or {}
                code = str(pr.get(code_field) or pr.get(name_field) or i)
                c.execute("""INSERT INTO admin_units (code, name, level, geom) VALUES (%s, %s, 'ward',
                    ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)), 3)))
                    ON CONFLICT (code) DO UPDATE SET name=EXCLUDED.name, geom=EXCLUDED.geom""",
                          ("W_" + code, str(pr.get(name_field) or code), json.dumps(f["geometry"])))
        return {"wards": len(gj["features"])}

    @router.post("/api/admin/compute")
    def compute():
        """Tính trung bình LST/NDVI/TVDI của từng phường cho từng năm từ ảnh đã lưu trong MinIO."""
        ensure()
        with db() as c:
            wards = c.execute("SELECT code, ST_AsGeoJSON(geom) AS g FROM admin_units WHERE level='ward'").fetchall()
            assets = c.execute("""SELECT DISTINCT ON (product_code, data_kind, extract(year FROM acq_date))
                    product_code, data_kind, extract(year FROM acq_date)::int AS y, s3_key
                FROM raster_assets
                WHERE source <> 'benchmark-seed' AND product_code IN ('LST','NDVI','TVDI')
                ORDER BY product_code, data_kind, extract(year FROM acq_date), id DESC""").fetchall()
        if not wards:
            raise HTTPException(400, "Chưa có ranh giới phường. Hãy nạp file GeoJSON phường trước.")
        res = {}
        for a in assets:
            with tempfile.TemporaryDirectory() as t:
                path = os.path.join(t, "x.tif")
                store.fget_object(bucket, a["s3_key"], path)
                with rasterio.open(path) as src:
                    for w in wards:
                        g = json.loads(w["g"])
                        if src.crs and src.crs.to_string() != "EPSG:4326":
                            g = transform_geom("EPSG:4326", src.crs, g)
                        try:
                            arr, _ = rmask(src, [g], crop=True, filled=False)
                        except ValueError:  # phường nằm ngoài vùng ảnh
                            continue
                        v = np.ma.masked_invalid(np.ma.masked_equal(arr[0].astype("float64"), -9999))
                        if v.count() > 0:
                            res.setdefault((w["code"], a["y"], a["data_kind"]), {})[a["product_code"].lower()] = float(v.mean())
        with db() as c:
            for (code, y, k), d in res.items():
                c.execute("""INSERT INTO ward_stats (ward_code, year, data_kind, lst, ndvi, tvdi)
                    VALUES (%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (ward_code, year, data_kind)
                    DO UPDATE SET lst=EXCLUDED.lst, ndvi=EXCLUDED.ndvi, tvdi=EXCLUDED.tvdi""",
                          (code, y, k, d.get("lst"), d.get("ndvi"), d.get("tvdi")))
        return {"wards": len(wards), "images": len(assets), "rows": len(res)}

    @router.get("/api/map/wards")
    def map_wards():
        with db() as c:
            rows = c.execute("""SELECT code, name,
                    ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, 0.0003), 5)::json AS geometry
                FROM admin_units WHERE level='ward' ORDER BY name""").fetchall()
        return {"type": "FeatureCollection", "features": [
            {"type": "Feature", "properties": {"code": r["code"], "name": r["name"]}, "geometry": r["geometry"]}
            for r in rows]}

    @router.get("/api/map/stats")
    def map_stats():
        ensure()
        with db() as c:
            return c.execute("SELECT ward_code, year, data_kind, lst, ndvi, tvdi FROM ward_stats").fetchall()

    app.include_router(router)