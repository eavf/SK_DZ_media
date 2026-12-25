-- Migration 006: krajiny článkov (Alžírsko, Tunisko, Niger, Mauritánia, Senegal) — countries.py
-- Spusti raz na DB (produkcia cez phpMyAdmin — dz_app nemá ALTER/CREATE; lokál: mysql -u root dz_news < …)
--
--   sources.country           — krajina média nastavená ručne v Zdroje (NULL = podľa config/countries.json a TLD)
--   article_countries         — krajiny článku; článok domáceho média má práve jednu
--   article_countries.basis   — prečo: source  = krajina média, ktoré článok vydalo
--                                      copy    = zahraničné médium prevzalo článok domáceho média
--                                      topic   = zahraničné médium, krajina spomenutá pri Slovensku
--                                      query   = zatiaľ len podľa dopytu, ktorý článok našiel
--                                      legacy  = článok spred zavedenia krajín
--                                      manual  = nastavil používateľ (automatika nemení)
--
-- Spusti PRED nasadením verzie s krajinami: doterajšie články (všetky z monitoringu Alžírska) dostanú 'dz'.
-- Opakované spustenie nič nezmení (články sa dopĺňajú len do prázdnej tabuľky).
-- Bez migrácie aplikácia beží ďalej, ale krajiny sa neukladajú a prepínač sa nezobrazí.

ALTER TABLE `sources`
  ADD COLUMN IF NOT EXISTS `country` char(2) DEFAULT NULL;

CREATE TABLE IF NOT EXISTS `article_countries` (
  `article_id` bigint(20)  NOT NULL,
  `country`    char(2)     NOT NULL,
  `basis`      varchar(10) NOT NULL,
  PRIMARY KEY (`article_id`, `country`),
  KEY `idx_ac_country` (`country`, `article_id`),
  CONSTRAINT `fk_ac_article` FOREIGN KEY (`article_id`) REFERENCES `articles` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

INSERT INTO `article_countries` (`article_id`, `country`, `basis`)
SELECT a.`id`, 'dz', 'legacy'
FROM `articles` a
WHERE NOT EXISTS (SELECT 1 FROM `article_countries`);
