# 把 panel 分片組回 panel.csv.gz 再解壓（Windows / Linux 都可跑）
import glob, gzip, shutil, urllib.request
BASE = "https://raw.githubusercontent.com/win0106/night-recorder/main/panel/"
import re
# 分片清單以 repo panel/ 資料夾為準，檔名 panel_part_aa 起
parts = []
i = 0
while True:
    name = f"panel_part_{chr(97 + i // 26)}{chr(97 + i % 26)}"
    try:
        urllib.request.urlretrieve(BASE + name, name)
        parts.append(name); i += 1
    except Exception:
        break
with open("panel.csv.gz", "wb") as out:
    for p in parts:
        out.write(open(p, "rb").read())
with gzip.open("panel.csv.gz", "rb") as f_in, open("panel.csv", "wb") as f_out:
    shutil.copyfileobj(f_in, f_out)
print("done: panel.csv")
