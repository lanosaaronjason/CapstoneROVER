"""
Run this once to initialize the database with demo data.
Usage: python init_db.py          (asks before replacing an existing database)
       python init_db.py --yes    (no prompt, for scripts)

WARNING: this DELETES every table and replaces it with demo data. An
existing database is backed up first to database/ironscout.db.bak-<time>.
"""
import sqlite3, os, sys, datetime, random, secrets
from werkzeug.security import generate_password_hash

# Both paths from this file's own folder. The folder used to be created
# relative to the current directory instead, so running this from anywhere
# but IronScout/ made a stray database/ folder and could not open the DB.
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'database', 'ironscout.db')
os.makedirs(os.path.dirname(DB), exist_ok=True)

if os.path.exists(DB):
    # This used to wipe the real database the moment it ran — every
    # mission, reading, detection and account — with no warning.
    if '--yes' not in sys.argv:
        print(f"This will DELETE all missions, sensor data, detections and operator\n"
              f"accounts in:\n  {DB}\nand replace them with demo data.")
        try:
            answer = input("Type 'yes' to continue: ")
        except EOFError:        # no keyboard attached (piped/scheduled run)
            answer = ''
        if answer.strip().lower() != 'yes':
            print("Cancelled — nothing was changed.")
            sys.exit(0)
    # sqlite's backup API, not a file copy: it also captures changes still
    # sitting in the WAL file, which a plain copy of the .db would miss.
    backup_path = f"{DB}.bak-{datetime.datetime.now():%Y%m%d_%H%M%S}"
    src, dst = sqlite3.connect(DB), sqlite3.connect(backup_path)
    src.backup(dst)
    dst.close(); src.close()
    print(f"[OK] Existing database backed up to {backup_path}")

# Random per-run passwords for the demo accounts. Fixed ones (admin123 …)
# were public to anyone who had seen this file, and app.py now warns about
# exactly those at startup.
demo_passwords = {name: secrets.token_urlsafe(9) for name in ('Admin', 'Operator1', 'Lanos')}

def h(p):
    """Hash a demo password the same way app.py's real hash_password()
    does now (Werkzeug salted hashing) — not the old unsalted SHA-256
    this replaced, so demo accounts created via this script aren't
    weaker than accounts created through the real admin panel."""
    return generate_password_hash(p)

conn = sqlite3.connect(DB)
cur = conn.cursor()
# Sticky at the database-file level (see app.py's init_db() for the full
# rationale) — set here too so a database created by this script starts
# in WAL mode from the very first connection, same as one created by the
# real app, rather than only picking it up the next time app.py runs.
cur.execute("PRAGMA journal_mode=WAL")
# Enforced here too so a mistake in this script's own insert order (a row
# referencing a parent that doesn't exist yet) fails loudly immediately,
# instead of producing a database that only reveals the problem later when
# the real app opens it with the same pragma (see app.py's get_db()).
cur.execute("PRAGMA foreign_keys = ON")

cur.executescript("""
DROP TABLE IF EXISTS VideoFeed;
DROP TABLE IF EXISTS SensorData;
DROP TABLE IF EXISTS Missions;
DROP TABLE IF EXISTS Rovers;
DROP TABLE IF EXISTS Operators;

CREATE TABLE Operators (
    Operator_ID   INTEGER PRIMARY KEY AUTOINCREMENT,
    Name          VARCHAR(100) NOT NULL,
    Password_hash VARCHAR(255) NOT NULL,
    Role          VARCHAR(50)  NOT NULL DEFAULT 'Operator'
);
CREATE TABLE Rovers (
    Rover_ID     INTEGER PRIMARY KEY AUTOINCREMENT,
    Name         VARCHAR(100) NOT NULL DEFAULT 'IronScout-01',
    Status       VARCHAR(50)  NOT NULL DEFAULT 'Idle',
    BatteryLevel DECIMAL(5,2) NOT NULL DEFAULT 100.00
);
CREATE TABLE Missions (
    Mission_ID  INTEGER PRIMARY KEY AUTOINCREMENT,
    Operator_ID INTEGER NOT NULL,
    Rover_ID    INTEGER NOT NULL,
    StartTime   DATETIME NOT NULL,
    EndTime     DATETIME,
    Location    VARCHAR(255) NOT NULL,
    Status      VARCHAR(50)  NOT NULL DEFAULT 'Active',
    FOREIGN KEY (Operator_ID) REFERENCES Operators(Operator_ID),
    FOREIGN KEY (Rover_ID)    REFERENCES Rovers(Rover_ID)
);
CREATE TABLE SensorData (
    Reading_ID  INTEGER PRIMARY KEY AUTOINCREMENT,
    Mission_ID  INTEGER NOT NULL,
    SensorType  VARCHAR(50)  NOT NULL,
    Value       VARCHAR(100) NOT NULL,
    Timestamp   DATETIME NOT NULL,
    AlertFlag   VARCHAR(3)   NOT NULL DEFAULT 'No',
    FOREIGN KEY (Mission_ID) REFERENCES Missions(Mission_ID)
);
CREATE TABLE VideoFeed (
    Frame_ID        INTEGER PRIMARY KEY AUTOINCREMENT,
    Mission_ID      INTEGER NOT NULL,
    Timestamp       DATETIME NOT NULL,
    DetectedObject  VARCHAR(100),
    ConfidenceScore DECIMAL(5,2),
    VideoPath       VARCHAR(255),   -- nullable, as in app.py: no photo = NULL
    Category        VARCHAR(50) DEFAULT 'person',
    FOREIGN KEY (Mission_ID) REFERENCES Missions(Mission_ID)
);
""")

# Seed operators
cur.execute("INSERT INTO Operators (Name, Password_hash, Role) VALUES (?,?,?)", ("Admin", h(demo_passwords["Admin"]), "Admin"))
cur.execute("INSERT INTO Operators (Name, Password_hash, Role) VALUES (?,?,?)", ("Operator1", h(demo_passwords["Operator1"]), "Operator"))
cur.execute("INSERT INTO Operators (Name, Password_hash, Role) VALUES (?,?,?)", ("Lanos", h(demo_passwords["Lanos"]), "Operator"))

# Seed rover
cur.execute("INSERT INTO Rovers (Name, Status, BatteryLevel) VALUES (?,?,?)", ("IronScout-01", "Idle", 87.5))

# Seed 3 completed missions
locations = [
    "Brgy. New Visayas, Panabo City",
    "Brgy. Sto. Tomas, Panabo City",
    "Brgy. J.P. Laurel, Panabo City"
]
base = datetime.datetime(2026, 3, 10, 8, 0, 0)
for i, loc in enumerate(locations):
    start = base + datetime.timedelta(days=i, hours=i*2)
    end   = start + datetime.timedelta(hours=1, minutes=30)
    cur.execute("INSERT INTO Missions (Operator_ID, Rover_ID, StartTime, EndTime, Location, Status) VALUES (?,?,?,?,?,?)",
        (1, 1, start.strftime('%Y-%m-%d %H:%M:%S'), end.strftime('%Y-%m-%d %H:%M:%S'), loc, 'Completed'))
    mid = cur.lastrowid
    # Sensor data
    for j in range(20):
        ts = start + datetime.timedelta(seconds=j*30)
        dist = round(random.uniform(40, 280), 2)
        alert = 'Yes' if dist < 30 else 'No'
        cur.execute("INSERT INTO SensorData (Mission_ID, SensorType, Value, Timestamp, AlertFlag) VALUES (?,?,?,?,?)",
            (mid, 'Ultrasonic', dist, ts.strftime('%Y-%m-%d %H:%M:%S'), alert))
        # Roll and Pitch, the names the rover actually sends (its sensor
        # thread reports both). The old single 'MPU6050' row matched
        # nothing on the Monitor page and showed as an unknown sensor.
        for axis in ('Roll', 'Pitch'):
            tilt = round(random.uniform(-5, 15), 2)
            talert = 'Yes' if abs(tilt) > 30 else 'No'
            cur.execute("INSERT INTO SensorData (Mission_ID, SensorType, Value, Timestamp, AlertFlag) VALUES (?,?,?,?,?)",
                (mid, axis, tilt, ts.strftime('%Y-%m-%d %H:%M:%S'), talert))
    # Detections
    for k in range(random.randint(1, 4)):
        ts = start + datetime.timedelta(minutes=random.randint(5, 80))
        conf = round(random.uniform(0.62, 0.97), 2)
        # No photo file exists for demo detections, so VideoPath is NULL —
        # the report then says "No screenshot". The old placeholder
        # 'stream' made it request /detections/stream: a broken image.
        cur.execute("INSERT INTO VideoFeed (Mission_ID, Timestamp, DetectedObject, ConfidenceScore, VideoPath) VALUES (?,?,?,?,?)",
            (mid, ts.strftime('%Y-%m-%d %H:%M:%S'), 'person', conf, None))

# 1 active mission
cur.execute("INSERT INTO Missions (Operator_ID, Rover_ID, StartTime, Location, Status) VALUES (?,?,?,?,?)",
    (2, 1, datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), "Brgy. Cagangohan, Panabo City", "Active"))
cur.execute("UPDATE Rovers SET Status='Active' WHERE Rover_ID=1")

conn.commit()
conn.close()
print("[OK] Database initialized with demo data.")
print("[OK] Demo logins (shown only now — change them in User Management):")
for name, pw in demo_passwords.items():
    print(f"       {name:<10} {pw}")