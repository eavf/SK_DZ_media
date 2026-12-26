-- Migration 008: odber denného e-mailu (subscriptions.py)
-- Spusti raz na DB po migrácii 007 (produkcia cez phpMyAdmin — dz_app nemá ALTER; lokál: mysql -u root dz_news < …)
--
--   users.daily_email — 1 = používateľ si v „Môj účet“ zapol denný prehľad článkov; chodí na users.email
--
-- Bez migrácie sa odber v účte nezobrazí a denný e-mail chodí ako doteraz len na NOTIFY_TO.

ALTER TABLE `users`
  ADD COLUMN IF NOT EXISTS `daily_email` tinyint(1) NOT NULL DEFAULT 0;
