-- Query DuckDB da usare interattivamente.
-- Avvio: duckdb, poi:
--   CREATE VIEW listings AS SELECT * FROM read_parquet('data/raw/snapshot_date=*/listings.parquet', hive_partitioning=true);

-- 1. Distribuzione €/m² per microzona (ultimo snapshot)
SELECT microzone,
       COUNT(*) AS n,
       ROUND(MIN(price/surface))     AS min_eur_m2,
       ROUND(QUANTILE(price/surface, 0.25)) AS q25,
       ROUND(MEDIAN(price/surface))  AS mediana,
       ROUND(QUANTILE(price/surface, 0.75)) AS q75,
       ROUND(MAX(price/surface))     AS max_eur_m2
FROM listings
WHERE price > 0 AND surface > 0
  AND snapshot_date = (SELECT MAX(snapshot_date) FROM listings)
GROUP BY microzone
HAVING n >= 5
ORDER BY mediana DESC;

-- 2. Nuovi annunci comparsi oggi rispetto a ieri
WITH today AS (SELECT * FROM listings WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM listings)),
     yesterday AS (SELECT id FROM listings WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM listings WHERE snapshot_date < (SELECT MAX(snapshot_date) FROM listings)))
SELECT t.title, t.microzone, t.price, t.surface, ROUND(t.price/t.surface) AS eur_m2, t.url
FROM today t
LEFT JOIN yesterday y USING (id)
WHERE y.id IS NULL
ORDER BY t.price;

-- 3. Annunci ritirati (erano ieri, non oggi) — spesso = venduti
WITH today AS (SELECT id FROM listings WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM listings)),
     yesterday AS (SELECT * FROM listings WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM listings WHERE snapshot_date < (SELECT MAX(snapshot_date) FROM listings)))
SELECT y.title, y.microzone, y.price, y.url
FROM yesterday y
LEFT JOIN today t USING (id)
WHERE t.id IS NULL;

-- 4. Tempo on-market (quanti giorni vediamo ogni annuncio)
SELECT id, title, url,
       MIN(snapshot_date) AS first_seen,
       MAX(snapshot_date) AS last_seen,
       DATE_DIFF('day', MIN(snapshot_date)::DATE, MAX(snapshot_date)::DATE) + 1 AS giorni_visto
FROM listings
GROUP BY id, title, url
ORDER BY giorni_visto DESC;

-- 5. Filtro personalizzato (modifica i parametri)
SELECT title, microzone, price, surface, rooms, bathrooms,
       ROUND(price/surface) AS eur_m2, floor, energy_class, url
FROM listings
WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM listings)
  AND price BETWEEN 150000 AND 350000
  AND surface BETWEEN 70 AND 120
  AND rooms >= 3
ORDER BY eur_m2;
