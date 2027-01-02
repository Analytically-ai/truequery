-- HelpHub customer-support (helpdesk) database. Target: DuckDB.
-- All TIMESTAMP columns are stored as naive UTC. Reporting uses America/New_York local time.

CREATE TABLE customers (
  customer_id INTEGER PRIMARY KEY,
  company     VARCHAR NOT NULL,
  tier        VARCHAR NOT NULL,            -- enterprise | pro | free
  country     VARCHAR,
  is_internal BOOLEAN NOT NULL             -- true = our own QA/staff org
);

INSERT INTO customers VALUES
 (1,'Northwind Bank','enterprise','US',false),
 (2,'Orbit Games','pro','US',false),
 (3,'Pinecone Dental','pro','CA',false),
 (4,'Quarry Tools','free','US',false),
 (5,'Riverbend Council','enterprise','GB',false),
 (6,'HelpHub Internal QA','enterprise','US',true),
 (7,'Sable Coffee','free','US',false),
 (8,'Tidewater Insurance','enterprise','US',false);

CREATE TABLE agents (
  agent_id   INTEGER PRIMARY KEY,
  agent_name VARCHAR NOT NULL,             -- display name, NOT unique
  team       VARCHAR NOT NULL,             -- Tier1 | Tier2 | Automation
  is_bot     BOOLEAN NOT NULL,
  hired_at   DATE NOT NULL,
  left_at    DATE                          -- NULL = still employed
);

INSERT INTO agents VALUES
 (1,'Ana Ortiz','Tier1',false,DATE '2022-03-01',NULL),
 (2,'Sam Lee','Tier1',false,DATE '2023-01-10',NULL),
 (3,'Sam Lee','Tier2',false,DATE '2021-06-01',NULL),
 (4,'Priya Nair','Tier2',false,DATE '2020-09-15',NULL),
 (5,'Answer Bot','Automation',true,DATE '2023-01-01',NULL),
 (6,'Tom Becker','Tier1',false,DATE '2022-05-01',DATE '2024-05-31'),
 (7,'Mei Chen','Tier2',false,DATE '2024-06-20',NULL);

CREATE TABLE tickets (
  ticket_id   INTEGER PRIMARY KEY,
  customer_id INTEGER,                     -- NULL = unknown sender (spam / unmatched email)
  channel     VARCHAR NOT NULL,            -- email | chat | phone
  priority    VARCHAR NOT NULL,            -- urgent | high | normal | low
  status      VARCHAR NOT NULL,            -- nightly snapshot: open | pending | solved | closed | merged
  created_at  TIMESTAMP NOT NULL,          -- UTC
  assignee_id INTEGER,                     -- agents.agent_id
  merged_into INTEGER                      -- surviving ticket when status = 'merged'
);

INSERT INTO tickets VALUES
 (1001,1,'email','high','solved',TIMESTAMP '2024-06-03 13:05:00',1,NULL),
 (1002,2,'chat','normal','solved',TIMESTAMP '2024-06-03 15:40:00',2,NULL),
 (1003,3,'email','low','closed',TIMESTAMP '2024-06-04 02:30:00',2,NULL),
 (1004,1,'phone','urgent','solved',TIMESTAMP '2024-06-04 14:00:00',4,NULL),
 (1005,6,'email','normal','solved',TIMESTAMP '2024-06-04 16:00:00',1,NULL),
 (1006,4,'chat','normal','open',TIMESTAMP '2024-06-05 03:15:00',3,NULL),
 (1007,5,'email','high','solved',TIMESTAMP '2024-06-05 09:20:00',4,NULL),
 (1008,5,'email','high','merged',TIMESTAMP '2024-06-05 09:25:00',NULL,1007),
 (1009,2,'chat','urgent','solved',TIMESTAMP '2024-06-05 20:10:00',3,NULL),
 (1010,7,'email','low','pending',TIMESTAMP '2024-06-06 11:00:00',1,NULL),
 (1011,1,'email','normal','solved',TIMESTAMP '2024-06-06 23:50:00',2,NULL),
 (1012,8,'phone','high','solved',TIMESTAMP '2024-06-07 01:10:00',3,NULL),
 (1013,3,'chat','normal','solved',TIMESTAMP '2024-06-07 12:00:00',1,NULL),
 (1014,NULL,'email','low','closed',TIMESTAMP '2024-06-07 13:00:00',NULL,NULL),
 (1015,2,'email','normal','solved',TIMESTAMP '2024-06-08 16:30:00',2,NULL),
 (1016,8,'email','urgent','solved',TIMESTAMP '2024-06-09 18:00:00',4,NULL),
 (1017,1,'chat','normal','open',TIMESTAMP '2024-06-10 02:00:00',1,NULL),
 (1018,5,'email','normal','solved',TIMESTAMP '2024-06-10 14:00:00',3,NULL),
 (1019,4,'email','low','solved',TIMESTAMP '2024-06-12 10:00:00',2,NULL),
 (1020,1,'phone','high','solved',TIMESTAMP '2024-06-14 15:00:00',4,NULL),
 (1021,2,'chat','normal','solved',TIMESTAMP '2024-06-18 19:00:00',1,NULL),
 (1022,8,'email','normal','pending',TIMESTAMP '2024-06-25 12:00:00',3,NULL),
 (1023,3,'email','high','solved',TIMESTAMP '2024-06-03 03:30:00',2,NULL);

CREATE TABLE ticket_events (
  event_id   INTEGER PRIMARY KEY,
  ticket_id  INTEGER NOT NULL,
  event_at   TIMESTAMP NOT NULL,           -- UTC
  event_type VARCHAR NOT NULL,             -- agent_reply | customer_reply | note | status_change
  agent_id   INTEGER,                      -- set for agent_reply / note / status_change by an agent
  new_status VARCHAR                       -- set for status_change only
);

INSERT INTO ticket_events VALUES
 (1,1001,TIMESTAMP '2024-06-03 13:20:00','note',1,NULL),
 (2,1001,TIMESTAMP '2024-06-03 13:50:00','agent_reply',1,NULL),
 (3,1001,TIMESTAMP '2024-06-03 16:05:00','status_change',1,'solved'),
 (4,1002,TIMESTAMP '2024-06-03 15:40:30','agent_reply',5,NULL),
 (5,1002,TIMESTAMP '2024-06-03 16:10:00','agent_reply',2,NULL),
 (6,1002,TIMESTAMP '2024-06-03 17:55:00','status_change',2,'solved'),
 (7,1003,TIMESTAMP '2024-06-04 13:00:00','agent_reply',2,NULL),
 (8,1003,TIMESTAMP '2024-06-04 13:30:00','status_change',2,'solved'),
 (9,1003,TIMESTAMP '2024-06-07 13:30:00','status_change',NULL,'closed'),
 (10,1004,TIMESTAMP '2024-06-04 14:20:00','agent_reply',4,NULL),
 (11,1004,TIMESTAMP '2024-06-04 16:45:00','status_change',4,'solved'),
 (12,1005,TIMESTAMP '2024-06-04 16:30:00','agent_reply',1,NULL),
 (13,1005,TIMESTAMP '2024-06-04 17:00:00','status_change',1,'solved'),
 (14,1006,TIMESTAMP '2024-06-05 03:15:20','agent_reply',5,NULL),
 (15,1006,TIMESTAMP '2024-06-05 04:00:00','note',3,NULL),
 (16,1007,TIMESTAMP '2024-06-05 10:50:00','agent_reply',4,NULL),
 (17,1007,TIMESTAMP '2024-06-05 12:00:00','status_change',4,'solved'),
 (18,1007,TIMESTAMP '2024-06-06 09:00:00','customer_reply',NULL,NULL),
 (19,1007,TIMESTAMP '2024-06-06 09:05:00','status_change',4,'open'),
 (20,1007,TIMESTAMP '2024-06-06 11:20:00','status_change',4,'solved'),
 (21,1008,TIMESTAMP '2024-06-05 09:30:00','status_change',4,'merged'),
 (22,1009,TIMESTAMP '2024-06-05 20:10:10','agent_reply',5,NULL),
 (23,1009,TIMESTAMP '2024-06-05 20:35:00','agent_reply',3,NULL),
 (24,1009,TIMESTAMP '2024-06-05 23:40:00','status_change',3,'solved'),
 (25,1010,TIMESTAMP '2024-06-06 14:00:00','agent_reply',1,NULL),
 (26,1010,TIMESTAMP '2024-06-06 14:01:00','status_change',1,'pending'),
 (27,1011,TIMESTAMP '2024-06-07 01:20:00','agent_reply',2,NULL),
 (28,1011,TIMESTAMP '2024-06-07 02:10:00','status_change',2,'solved'),
 (29,1012,TIMESTAMP '2024-06-07 01:40:00','agent_reply',3,NULL),
 (30,1012,TIMESTAMP '2024-06-07 03:10:00','status_change',3,'solved'),
 (31,1012,TIMESTAMP '2024-06-08 15:00:00','customer_reply',NULL,NULL),
 (32,1012,TIMESTAMP '2024-06-08 15:02:00','status_change',3,'open'),
 (33,1012,TIMESTAMP '2024-06-08 18:00:00','status_change',3,'solved'),
 (34,1013,TIMESTAMP '2024-06-07 12:00:15','agent_reply',5,NULL),
 (35,1013,TIMESTAMP '2024-06-07 12:05:00','note',1,NULL),
 (36,1013,TIMESTAMP '2024-06-07 12:12:00','agent_reply',1,NULL),
 (37,1013,TIMESTAMP '2024-06-07 12:40:00','status_change',1,'solved'),
 (38,1014,TIMESTAMP '2024-06-07 13:05:00','status_change',NULL,'closed'),
 (39,1015,TIMESTAMP '2024-06-08 22:30:00','agent_reply',2,NULL),
 (40,1015,TIMESTAMP '2024-06-09 10:00:00','status_change',2,'solved'),
 (41,1016,TIMESTAMP '2024-06-09 18:45:00','agent_reply',4,NULL),
 (42,1016,TIMESTAMP '2024-06-09 21:15:00','status_change',4,'solved'),
 (43,1017,TIMESTAMP '2024-06-10 02:00:05','agent_reply',5,NULL),
 (44,1017,TIMESTAMP '2024-06-10 02:30:00','agent_reply',1,NULL),
 (45,1018,TIMESTAMP '2024-06-10 15:00:00','agent_reply',3,NULL),
 (46,1018,TIMESTAMP '2024-06-11 10:30:00','status_change',3,'solved'),
 (47,1019,TIMESTAMP '2024-06-12 12:00:00','agent_reply',2,NULL),
 (48,1019,TIMESTAMP '2024-06-12 12:30:00','status_change',2,'solved'),
 (49,1020,TIMESTAMP '2024-06-14 15:40:00','agent_reply',4,NULL),
 (50,1020,TIMESTAMP '2024-06-14 17:00:00','status_change',4,'solved'),
 (51,1021,TIMESTAMP '2024-06-18 19:00:10','agent_reply',5,NULL),
 (52,1021,TIMESTAMP '2024-06-18 19:20:00','agent_reply',1,NULL),
 (53,1021,TIMESTAMP '2024-06-18 20:00:00','status_change',1,'solved'),
 (54,1021,TIMESTAMP '2024-06-19 08:55:00','customer_reply',NULL,NULL),
 (55,1021,TIMESTAMP '2024-06-19 09:00:00','status_change',1,'open'),
 (56,1022,TIMESTAMP '2024-06-25 13:00:00','agent_reply',3,NULL),
 (57,1022,TIMESTAMP '2024-06-25 13:05:00','status_change',3,'pending'),
 (58,1023,TIMESTAMP '2024-06-03 04:00:00','agent_reply',2,NULL),
 (59,1023,TIMESTAMP '2024-06-03 06:00:00','status_change',2,'solved');

CREATE TABLE csat_responses (
  response_id  INTEGER PRIMARY KEY,
  ticket_id    INTEGER NOT NULL,
  submitted_at TIMESTAMP NOT NULL,         -- UTC
  score        INTEGER                     -- 1..5, NULL = survey opened but not answered
);

INSERT INTO csat_responses VALUES
 (1,1001,TIMESTAMP '2024-06-03 18:00:00',5),
 (2,1002,TIMESTAMP '2024-06-03 19:00:00',2),
 (3,1002,TIMESTAMP '2024-06-04 09:00:00',4),
 (4,1004,TIMESTAMP '2024-06-04 20:00:00',5),
 (5,1005,TIMESTAMP '2024-06-04 20:00:00',1),
 (6,1007,TIMESTAMP '2024-06-05 13:00:00',2),
 (7,1007,TIMESTAMP '2024-06-06 12:00:00',1),
 (8,1009,TIMESTAMP '2024-06-06 01:00:00',3),
 (9,1011,TIMESTAMP '2024-06-07 05:00:00',5),
 (10,1012,TIMESTAMP '2024-06-07 06:00:00',4),
 (11,1013,TIMESTAMP '2024-06-07 14:00:00',NULL),
 (12,1015,TIMESTAMP '2024-06-09 12:00:00',5),
 (13,1016,TIMESTAMP '2024-06-10 09:00:00',2),
 (14,1019,TIMESTAMP '2024-06-12 14:00:00',4),
 (15,1020,TIMESTAMP '2024-06-14 19:00:00',5),
 (16,1020,TIMESTAMP '2024-06-15 08:00:00',5);

CREATE TABLE sla_targets (
  priority               VARCHAR PRIMARY KEY,
  first_response_minutes INTEGER NOT NULL,
  resolution_hours       INTEGER NOT NULL
);

INSERT INTO sla_targets VALUES
 ('urgent',30,8),('high',60,24),('normal',240,48),('low',480,72);

CREATE TABLE time_logs (
  log_id    INTEGER PRIMARY KEY,
  ticket_id INTEGER NOT NULL,
  agent_id  INTEGER NOT NULL,
  logged_on DATE NOT NULL,                 -- New York local date the work happened
  minutes   INTEGER NOT NULL               -- one row per work session
);

INSERT INTO time_logs VALUES
 (1,1001,1,DATE '2024-06-03',30),
 (2,1001,1,DATE '2024-06-03',15),
 (3,1002,2,DATE '2024-06-03',20),
 (4,1003,2,DATE '2024-06-04',30),
 (5,1004,4,DATE '2024-06-04',45),
 (6,1004,3,DATE '2024-06-04',30),
 (7,1005,1,DATE '2024-06-04',20),
 (8,1007,4,DATE '2024-06-05',30),
 (9,1007,4,DATE '2024-06-06',30),
 (10,1009,3,DATE '2024-06-05',25),
 (11,1011,2,DATE '2024-06-06',20),
 (12,1012,3,DATE '2024-06-06',45),
 (13,1013,1,DATE '2024-06-07',15),
 (14,1015,2,DATE '2024-06-09',30),
 (15,1016,4,DATE '2024-06-09',60),
 (16,1018,3,DATE '2024-06-11',30),
 (17,1019,2,DATE '2024-06-12',20),
 (18,1020,4,DATE '2024-06-14',30),
 (19,1021,1,DATE '2024-06-18',15),
 (20,1021,1,DATE '2024-06-19',25);
