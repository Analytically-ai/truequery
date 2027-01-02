-- CloudNote (B2B note-taking SaaS) billing database. Target: SQLite.
-- All timestamps are UTC text. Most are 'YYYY-MM-DD HH:MM:SS'; some rows imported
-- from the old CRM use ISO 'YYYY-MM-DDTHH:MM:SS'.

CREATE TABLE plans (
  plan_id          TEXT PRIMARY KEY,
  plan_name        TEXT NOT NULL,
  tier             TEXT NOT NULL,          -- starter | team | enterprise
  billing_interval TEXT NOT NULL,          -- month | year
  price_cents      INTEGER NOT NULL        -- USD list price per seat per billing interval
);

INSERT INTO plans VALUES
 ('starter_m','Starter Monthly','starter','month',1200),
 ('starter_y','Starter Annual','starter','year',12000),
 ('team_m','Team Monthly','team','month',2500),
 ('team_y','Team Annual','team','year',24000),
 ('ent_y','Enterprise Annual','enterprise','year',60000),
 ('legacy_m','Team Legacy (grandfathered)','team','month',2000);

CREATE TABLE accounts (
  account_id   INTEGER PRIMARY KEY,
  account_name TEXT NOT NULL,
  country      TEXT,
  email_domain TEXT,
  created_at   TEXT,                       -- UTC
  is_test      INTEGER                     -- 1 = test, 0 = real, NULL = legacy import (treated as real)
);

INSERT INTO accounts VALUES
 (1,'Acme Analytics','US','acme.com','2023-11-02 14:00:00',0),
 (2,'Birch & Co','GB','birch.co.uk','2024-01-15 09:30:00',0),
 (3,'Cobalt Labs','DE','cobalt.de','2024-01-31 23:45:00',0),
 (4,'Dune Media','US','dunemedia.com','2024-02-10 17:20:00',NULL),
 (5,'QA Sandbox','US','cloudnote.io','2024-02-11 08:00:00',1),
 (6,'Evergreen Health','US','evergreen.org','2024-03-05T16:20:00',0),
 (7,'Fjord AS','NO','fjord.no','2024-03-18 07:45:00',0),
 (8,'Internal Demo','US','CloudNote.io','2024-03-20 12:00:00',0),
 (9,'Granite Legal','US','granitelegal.com','2024-03-31 22:10:00',NULL),
 (10,'Helix Bio','FR','helixbio.fr','2024-04-02 09:00:00',0),
 (11,'Iris Studio','US','example.com','2024-04-09 15:00:00',0),
 (12,'Juniper Schools','US','juniper.edu','2024-05-14 13:30:00',0),
 (13,'Kite Robotics','DE','kite.de','2024-05-30 10:00:00',0),
 (14,'Lumen Partners','US','lumen.com','2024-06-03 11:00:00',0),
 (15,'Moss Architects','US','mossarch.com','2024-03-01 00:00:00',0);

CREATE TABLE subscriptions (
  subscription_id INTEGER PRIMARY KEY,
  account_id      INTEGER NOT NULL REFERENCES accounts(account_id),
  plan_id         TEXT NOT NULL REFERENCES plans(plan_id),
  status          TEXT NOT NULL,           -- trialing | active | past_due | canceled
  started_at      TEXT NOT NULL,           -- UTC
  canceled_at     TEXT,                    -- UTC, NULL if not canceled
  seats           INTEGER NOT NULL,
  discount_pct    REAL                     -- percent off list price, NULL = no discount
);

INSERT INTO subscriptions VALUES
 (101,1,'team_m','active','2023-11-02 14:05:00',NULL,10,NULL),
 (102,2,'starter_y','active','2024-01-15 09:35:00',NULL,5,10),
 (103,3,'team_m','canceled','2024-02-01 00:10:00','2024-05-20 08:00:00',8,NULL),
 (104,3,'team_y','active','2024-05-20 08:00:00',NULL,8,NULL),
 (105,4,'legacy_m','past_due','2024-02-10 17:30:00',NULL,3,NULL),
 (106,5,'ent_y','active','2024-02-11 08:10:00',NULL,50,NULL),
 (107,6,'ent_y','active','2024-03-05 16:30:00',NULL,20,25),
 (108,7,'starter_m','canceled','2024-03-18 07:50:00','2024-04-01 10:00:00',4,NULL),
 (109,8,'team_m','active','2024-03-20 12:05:00',NULL,5,NULL),
 (110,9,'starter_m','active','2024-04-01 00:00:00',NULL,2,NULL),
 (111,10,'team_m','canceled','2024-04-02 09:10:00','2024-06-15 12:00:00',6,NULL),
 (112,11,'starter_m','active','2024-04-09 15:10:00',NULL,3,NULL),
 (113,12,'starter_y','active','2024-05-14 13:40:00',NULL,30,20),
 (114,13,'team_m','trialing','2024-05-30 10:05:00',NULL,3,NULL),
 (115,14,'team_m','active','2024-06-03 11:10:00',NULL,4,0),
 (116,7,'starter_m','active','2024-04-01 10:00:00',NULL,4,NULL);

CREATE TABLE invoices (
  invoice_id      INTEGER PRIMARY KEY,
  account_id      INTEGER NOT NULL REFERENCES accounts(account_id),
  subscription_id INTEGER REFERENCES subscriptions(subscription_id),  -- NULL for one-off services invoices
  issued_at       TEXT NOT NULL,           -- UTC
  currency        TEXT NOT NULL,           -- USD | EUR | GBP
  amount_cents    INTEGER NOT NULL,        -- minor units of the invoice currency
  status          TEXT NOT NULL            -- open | paid | void
);

INSERT INTO invoices VALUES
 (5001,1,101,'2024-01-02 00:00:00','USD',25000,'paid'),
 (5002,1,101,'2024-02-02 00:00:00','USD',25000,'paid'),
 (5003,1,101,'2024-03-02 00:00:00','USD',25000,'paid'),
 (5004,1,101,'2024-04-02 00:00:00','USD',25000,'paid'),
 (5005,1,101,'2024-05-02 00:00:00','USD',25000,'paid'),
 (5006,1,101,'2024-06-02 00:00:00','USD',25000,'paid'),
 (5007,2,102,'2024-01-15 09:35:00','GBP',43000,'paid'),
 (5008,3,103,'2024-02-01 00:10:00','EUR',18500,'paid'),
 (5009,3,103,'2024-03-01 00:10:00','EUR',18500,'paid'),
 (5010,3,103,'2024-04-01 00:10:00','EUR',18500,'paid'),
 (5011,3,103,'2024-05-01 00:10:00','EUR',18500,'paid'),
 (5012,3,104,'2024-05-20 08:00:00','EUR',176000,'paid'),
 (5013,4,105,'2024-03-10 17:30:00','USD',6000,'paid'),
 (5014,4,105,'2024-04-10 17:30:00','USD',6000,'paid'),
 (5015,4,105,'2024-05-10 17:30:00','USD',6000,'open'),
 (5016,4,105,'2024-06-10 17:30:00','USD',6000,'open'),
 (5017,5,106,'2024-02-11 08:10:00','USD',300000,'paid'),
 (5018,6,107,'2024-03-05 16:30:00','USD',900000,'paid'),
 (5019,8,109,'2024-04-20 12:05:00','USD',12500,'paid'),
 (5020,9,110,'2024-04-01 00:00:00','USD',2400,'paid'),
 (5021,9,110,'2024-05-01 00:00:00','USD',2400,'paid'),
 (5022,9,110,'2024-06-01 00:00:00','USD',2400,'paid'),
 (5023,10,111,'2024-04-02 09:10:00','EUR',14000,'paid'),
 (5024,10,111,'2024-05-02 09:10:00','EUR',14000,'paid'),
 (5025,10,111,'2024-06-02 09:10:00','EUR',14000,'paid'),
 (5026,12,113,'2024-05-14 13:40:00','USD',288000,'paid'),
 (5027,14,115,'2024-06-03 11:10:00','USD',10000,'paid'),
 (5028,7,116,'2024-04-01 10:00:00','EUR',4400,'paid'),
 (5029,7,116,'2024-05-01 10:00:00','EUR',4400,'paid'),
 (5030,7,116,'2024-06-01 10:00:00','EUR',4400,'paid'),
 (5031,12,NULL,'2024-06-12 09:00:00','USD',150000,'paid'),
 (5032,11,112,'2024-06-09 15:10:00','USD',3600,'void');

CREATE TABLE payments (
  payment_id   INTEGER PRIMARY KEY,
  invoice_id   INTEGER NOT NULL REFERENCES invoices(invoice_id),
  attempted_at TEXT NOT NULL,              -- UTC
  kind         TEXT NOT NULL,              -- charge | refund
  status       TEXT NOT NULL,              -- succeeded | failed
  amount_cents INTEGER NOT NULL,           -- always positive, invoice currency minor units
  method       TEXT NOT NULL               -- card | ach | sepa | wire
);

INSERT INTO payments VALUES
 (7001,5001,'2024-01-02 00:05:00','charge','succeeded',25000,'card'),
 (7002,5002,'2024-02-02 00:05:00','charge','succeeded',25000,'card'),
 (7003,5003,'2024-03-02 00:05:00','charge','failed',25000,'card'),
 (7004,5003,'2024-03-03 00:05:00','charge','succeeded',25000,'card'),
 (7005,5004,'2024-04-02 00:05:00','charge','succeeded',25000,'card'),
 (7006,5005,'2024-05-02 00:05:00','charge','failed',25000,'card'),
 (7007,5005,'2024-05-03 00:05:00','charge','failed',25000,'card'),
 (7008,5005,'2024-05-04 00:05:00','charge','succeeded',25000,'card'),
 (7009,5006,'2024-06-02 00:05:00','charge','succeeded',25000,'card'),
 (7010,5007,'2024-01-16 10:00:00','charge','succeeded',43000,'wire'),
 (7011,5008,'2024-02-03 09:00:00','charge','succeeded',18500,'sepa'),
 (7012,5009,'2024-03-03 09:00:00','charge','succeeded',18500,'sepa'),
 (7013,5010,'2024-04-03 09:00:00','charge','succeeded',18500,'sepa'),
 (7014,5011,'2024-05-03 09:00:00','charge','succeeded',18500,'sepa'),
 (7015,5012,'2024-05-22 09:00:00','charge','succeeded',176000,'sepa'),
 (7016,5013,'2024-03-10 17:35:00','charge','succeeded',6000,'card'),
 (7017,5014,'2024-04-10 17:35:00','charge','failed',6000,'card'),
 (7018,5014,'2024-04-12 08:00:00','charge','succeeded',6000,'card'),
 (7019,5015,'2024-05-10 17:35:00','charge','failed',6000,'card'),
 (7020,5015,'2024-05-13 17:35:00','charge','failed',6000,'card'),
 (7021,5016,'2024-06-10 17:35:00','charge','failed',6000,'card'),
 (7022,5017,'2024-02-11 08:15:00','charge','succeeded',300000,'wire'),
 (7023,5018,'2024-03-08 12:00:00','charge','succeeded',900000,'ach'),
 (7024,5019,'2024-04-20 12:10:00','charge','succeeded',12500,'card'),
 (7025,5020,'2024-04-01 00:05:00','charge','succeeded',2400,'card'),
 (7026,5021,'2024-05-01 00:05:00','charge','succeeded',2400,'card'),
 (7027,5022,'2024-06-01 00:05:00','charge','succeeded',2400,'card'),
 (7028,5023,'2024-04-03 10:00:00','charge','succeeded',14000,'sepa'),
 (7029,5024,'2024-05-03 10:00:00','charge','succeeded',14000,'sepa'),
 (7030,5025,'2024-06-03 10:00:00','charge','succeeded',14000,'sepa'),
 (7031,5025,'2024-06-16 09:00:00','refund','succeeded',7000,'sepa'),
 (7032,5026,'2024-05-14 13:45:00','charge','failed',288000,'card'),
 (7033,5026,'2024-05-20 10:00:00','charge','succeeded',288000,'ach'),
 (7034,5027,'2024-06-03 11:15:00','charge','succeeded',10000,'card'),
 (7035,5028,'2024-04-01 10:05:00','charge','succeeded',4400,'card'),
 (7036,5029,'2024-05-01 10:05:00','charge','succeeded',4400,'card'),
 (7037,5030,'2024-06-01 10:05:00','charge','failed',4400,'card'),
 (7038,5030,'2024-06-02 10:05:00','charge','succeeded',4400,'card'),
 (7039,5031,'2024-06-14 16:00:00','charge','succeeded',150000,'wire'),
 (7040,5018,'2024-06-20 15:00:00','refund','succeeded',30000,'ach'),
 (7041,5012,'2024-06-25 09:00:00','refund','failed',10000,'sepa');

CREATE TABLE fx_rates (
  month        TEXT NOT NULL,              -- 'YYYY-MM' (UTC calendar month)
  currency     TEXT NOT NULL,              -- non-USD currencies only
  usd_per_unit REAL NOT NULL,
  PRIMARY KEY (month, currency)
);

INSERT INTO fx_rates VALUES
 ('2024-01','EUR',1.09),('2024-02','EUR',1.08),('2024-03','EUR',1.09),
 ('2024-04','EUR',1.07),('2024-05','EUR',1.08),('2024-06','EUR',1.07),
 ('2024-01','GBP',1.27),('2024-02','GBP',1.26),('2024-03','GBP',1.27),
 ('2024-04','GBP',1.25),('2024-05','GBP',1.26),('2024-06','GBP',1.27);

CREATE TABLE users (
  user_id        INTEGER PRIMARY KEY,
  account_id     INTEGER NOT NULL REFERENCES accounts(account_id),
  email          TEXT NOT NULL,
  role           TEXT NOT NULL,            -- admin | member | support
  created_at     TEXT NOT NULL,            -- UTC
  last_login_at  TEXT,                     -- UTC, NULL = never logged in
  deactivated_at TEXT                      -- UTC, NULL = still enabled
);

INSERT INTO users VALUES
 (1,1,'kim@acme.com','admin','2023-11-02 14:10:00','2024-06-28 09:00:00',NULL),
 (2,1,'raj@acme.com','member','2023-11-05 10:00:00','2024-06-10 12:00:00',NULL),
 (3,1,'lee@acme.com','member','2023-12-01 10:00:00','2024-04-20 12:00:00',NULL),
 (4,1,'support+acme@cloudnote.io','support','2024-01-10 10:00:00','2024-06-25 10:00:00',NULL),
 (5,2,'ann@birch.co.uk','admin','2024-01-15 09:40:00','2024-06-30 21:00:00',NULL),
 (6,2,'bo@birch.co.uk','member','2024-01-20 09:00:00',NULL,NULL),
 (7,3,'jan@cobalt.de','admin','2024-02-01 00:15:00','2024-06-15 08:00:00',NULL),
 (8,3,'eva@cobalt.de','member','2024-02-05 08:00:00','2024-06-20 08:00:00','2024-06-22 00:00:00'),
 (9,4,'max@dunemedia.com','admin','2024-02-10 17:25:00','2024-05-02 10:00:00',NULL),
 (10,6,'dr.ng@evergreen.org','admin','2024-03-05 16:25:00','2024-06-29 14:00:00',NULL),
 (11,6,'it@evergreen.org','member','2024-03-06 09:00:00','2024-06-01 00:30:00',NULL),
 (12,6,'nurse@evergreen.org','member','2024-03-07 09:00:00','2024-05-31 23:30:00',NULL),
 (13,7,'ola@fjord.no','admin','2024-03-18 07:50:00','2024-06-12 07:00:00',NULL),
 (14,9,'pat@granitelegal.com','admin','2024-03-31 22:15:00','2024-06-05 16:00:00',NULL),
 (15,12,'dean@juniper.edu','admin','2024-05-14 13:35:00','2024-06-27 15:00:00',NULL),
 (16,12,'t1@juniper.edu','member','2024-05-20 10:00:00','2024-06-18 10:00:00',NULL),
 (17,12,'t2@juniper.edu','member','2024-05-20 10:00:00','2024-06-18 11:00:00',NULL),
 (18,14,'ivy@lumen.com','admin','2024-06-03 11:05:00',NULL,NULL),
 (19,5,'qa1@cloudnote.io','admin','2024-02-11 08:05:00','2024-06-30 10:00:00',NULL),
 (20,8,'demo@cloudnote.io','admin','2024-03-20 12:02:00','2024-06-29 10:00:00',NULL),
 (21,10,'luc@helixbio.fr','admin','2024-04-02 09:05:00','2024-06-14 10:00:00',NULL);
