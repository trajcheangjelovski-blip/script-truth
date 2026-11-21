"""Consistent SQLite online backup, including committed WAL data. No destructive cleanup."""
import argparse
from pathlib import Path
import sqlite3

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('source',type=Path);parser.add_argument('destination',type=Path)
    args=parser.parse_args()
    if not args.source.is_file(): parser.error('Source database does not exist')
    if args.destination.exists(): parser.error('Destination already exists; choose a new backup filename')
    args.destination.parent.mkdir(parents=True,exist_ok=True)
    source=sqlite3.connect(args.source.resolve().as_uri()+'?mode=ro',uri=True)
    destination=sqlite3.connect(args.destination)
    try:
        source.backup(destination)
        if destination.execute('PRAGMA integrity_check').fetchone()[0]!='ok': raise RuntimeError('Backup integrity check failed')
    finally: destination.close();source.close()
    print('Backup verified:',args.destination)

if __name__=='__main__': main()
