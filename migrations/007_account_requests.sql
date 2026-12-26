-- Migration 007: e-mail používateľa a žiadosti o účet (account_requests.py)
-- Spusti raz na DB (produkcia cez phpMyAdmin — dz_app nemá CREATE; lokál: mysql -u root dz_news < …)
--
--   users.email    — e-mail účtu (zo žiadosti alebo ho doplní admin v Používateľoch); pri nových
--                    účtoch povinný, doterajšie majú NULL, kým sa nedoplní — prihlásiť sa dá aj tak
--   user_id        — NULL = čaká na rozhodnutie, inak účet, ktorý zo žiadosti vznikol (zmazaním účtu sa zmaže aj žiadosť)
--   password_hash  — heslo zvolené žiadateľom; po schválení sa presunie do users a tu sa vymaže
--
-- Zamietnutá žiadosť sa zmaže celá. Bez migrácie sa odkaz „Požiadať o účet“ ani e-maily nezobrazia, ostatné funguje ďalej.
-- Opakované spustenie nič nezmení. Stĺpec musí vzniknúť pred tabuľkou: aplikácia podľa nej spozná, že migrácia prebehla.

ALTER TABLE `users`
  ADD COLUMN IF NOT EXISTS `email` varchar(190) DEFAULT NULL;

CREATE TABLE IF NOT EXISTS `account_requests` (
  `id`            int(11)      NOT NULL AUTO_INCREMENT,
  `username`      varchar(64)  NOT NULL,
  `password_hash` varchar(255) DEFAULT NULL,
  `full_name`     varchar(100) NOT NULL,
  `email`         varchar(190) NOT NULL,
  `organization`  varchar(150) DEFAULT NULL,
  `reason`        varchar(500) NOT NULL,
  `created_at`    datetime     NOT NULL DEFAULT current_timestamp(),
  `user_id`       int(11)      DEFAULT NULL,
  `decided_at`    datetime     DEFAULT NULL,
  `decided_by`    varchar(64)  DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `username` (`username`),
  KEY `idx_ar_user` (`user_id`),
  CONSTRAINT `fk_ar_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
