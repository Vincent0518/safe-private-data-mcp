from pathlib import Path
import sqlite3
from zipfile import ZipFile, ZIP_DEFLATED
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "sample_data"
DATA.mkdir(exist_ok=True)
db = DATA / "northstar_ops.db"
if db.exists(): db.unlink()
with sqlite3.connect(db) as conn:
    conn.executescript("""
    CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL);
    CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, order_date TEXT NOT NULL, total REAL NOT NULL, status TEXT NOT NULL);
    CREATE TABLE inventory (sku TEXT PRIMARY KEY, product TEXT NOT NULL, quantity INTEGER NOT NULL, reorder_level INTEGER NOT NULL);
    CREATE TABLE payments (payment_id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL, amount REAL NOT NULL, status TEXT NOT NULL);
    INSERT INTO customers VALUES (1,'Juniper Market','West'),(2,'Cedar & Stone','Central'),(3,'Lumen Supply','East');
    INSERT INTO orders VALUES (1001,1,'2026-10-04',1250.00,'shipped'),(1002,2,'2026-10-11',875.50,'shipped'),(1003,3,'2026-10-19',640.00,'processing');
    INSERT INTO inventory VALUES ('NS-101','Packing tape',42,20),('NS-204','Shipping cartons',12,18),('NS-330','Label rolls',75,25);
    INSERT INTO payments VALUES (1,1001,1250.00,'settled'),(2,1002,850.50,'settled'),(3,1003,0.00,'pending');
    """)
def col(index):
    result = ""
    while index:
        index, rem = divmod(index - 1, 26)
        result = chr(65 + rem) + result
    return result

def worksheet(rows):
    body = []
    for rn, row in enumerate(rows, 1):
        cells = []
        for ci, value in enumerate(row, 1):
            ref = f"{col(ci)}{rn}"
            if isinstance(value, (int, float)):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>')
        body.append(f'<row r="{rn}">{"".join(cells)}</row>')
    return '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + "".join(body) + "</sheetData></worksheet>"

sheets = [
    ("Orders", [["order_id", "customer", "total", "status"], [1001,"Juniper Market",1250.00,"shipped"], [1002,"Cedar & Stone",875.50,"shipped"], [1003,"Lumen Supply",640.00,"processing"]]),
    ("Settlements", [["settlement_id","order_id","amount","status"], ["ST-1",1001,1250.00,"settled"], ["ST-2",1002,850.50,"settled"], ["ST-3",1003,600.00,"partial"]]),
    ("Inventory", [["sku","product","quantity","reorder_level"], ["NS-101","Packing tape",42,20], ["NS-204","Shipping cartons",12,18], ["NS-330","Label rolls",75,25]]),
]
with ZipFile(DATA / "q4_orders_demo.xlsx", "w", ZIP_DEFLATED) as archive:
    archive.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1, 4)) + '</Types>')
    archive.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    archive.writestr("xl/workbook.xml", '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>' + "".join(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>' for i, (name, _) in enumerate(sheets, 1)) + '</sheets></workbook>')
    archive.writestr("xl/_rels/workbook.xml.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, 4)) + '</Relationships>')
    for i, (_, rows) in enumerate(sheets, 1): archive.writestr(f"xl/worksheets/sheet{i}.xml", worksheet(rows))
