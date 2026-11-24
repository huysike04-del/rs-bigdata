-- CSDL PostgreSQL/PostGIS dùng chung (trường hợp tổng quát) cho ảnh viễn thám + sản phẩm giải đoán
CREATE EXTENSION IF NOT EXISTS postgis;

-- Phân biệt nguồn gốc dữ liệu: hiện trạng (tính từ GEE) / dự báo (mô hình) / giả lập
CREATE TYPE data_kind AS ENUM ('observed', 'forecast', 'simulated');

-- Danh mục sản phẩm/chỉ số: thêm chỉ số mới chỉ cần INSERT một dòng, không đổi schema
CREATE TABLE dim_product (
  code        text PRIMARY KEY,
  name        text NOT NULL,
  unit        text,
  description text
);
INSERT INTO dim_product (code, name, unit, description) VALUES
  ('LST',  'Nhiệt độ bề mặt đất', '°C', 'Land Surface Temperature'),
  ('NDVI', 'Chỉ số thực vật',     NULL, 'Normalized Difference Vegetation Index'),
  ('TVDI', 'Chỉ số khô hạn',      NULL, 'Temperature Vegetation Dryness Index');

-- Ranh giới khu vực nghiên cứu (TP.HCM sau sáp nhập, không gồm Côn Đảo) và các đơn vị hành chính
CREATE TABLE admin_units (
  id    serial PRIMARY KEY,
  code  text UNIQUE NOT NULL,
  name  text NOT NULL,
  level text,
  geom  geometry(MultiPolygon, 4326) NOT NULL
);
CREATE INDEX admin_units_geom_gist ON admin_units USING gist (geom);

-- Metadata từng ảnh/sản phẩm; file thật nằm ở Object Storage (MinIO) theo s3_key.
-- Phân vùng (partition) theo ngày thu nhận để tối ưu truy vấn theo thời gian.
CREATE TABLE raster_assets (
  id            bigint GENERATED ALWAYS AS IDENTITY,
  product_code  text      NOT NULL REFERENCES dim_product(code),
  data_kind     data_kind NOT NULL,
  source        text      NOT NULL,          -- 'GEE' hoặc tên nguồn khác
  model_name    text,                        -- tên mô hình dự báo/giả lập (nếu có)
  satellite     text,
  acq_date      date      NOT NULL,          -- ngày thu nhận (observed) hoặc ngày dự báo (forecast)
  crs           text,
  resolution    double precision,            -- theo đơn vị của CRS
  width         int,
  height        int,
  bbox          geometry(Polygon, 4326) NOT NULL,
  s3_bucket     text NOT NULL,
  s3_key        text NOT NULL,
  size_bytes    bigint,
  is_cog        boolean DEFAULT false,
  stat_min      double precision,
  stat_max      double precision,
  stat_mean     double precision,
  stat_std      double precision,
  created_at    timestamptz DEFAULT now(),
  PRIMARY KEY (id, acq_date)
) PARTITION BY RANGE (acq_date);

DO $$
BEGIN
  FOR y IN 2017..2030 LOOP
    EXECUTE format(
      'CREATE TABLE raster_assets_%s PARTITION OF raster_assets FOR VALUES FROM (%L) TO (%L)',
      y, make_date(y,1,1), make_date(y+1,1,1));
  END LOOP;
END $$;
CREATE TABLE raster_assets_default PARTITION OF raster_assets DEFAULT;

-- Chỉ mục không gian (GiST) và chỉ mục theo sản phẩm/thời gian/loại dữ liệu
CREATE INDEX raster_assets_bbox_gist ON raster_assets USING gist (bbox);
CREATE INDEX raster_assets_prod_date ON raster_assets (product_code, acq_date);
CREATE INDEX raster_assets_kind      ON raster_assets (data_kind);
