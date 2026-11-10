import json

text = "import sqlite3"
# from plugins import graph


def load(raw):
    return json.loads(raw)
