"""Minimal reproduction: does DuckDB enforce max_temp_directory_size on a spilling sort?

Usage: .venv/bin/python scripts/repro_temp_dir_limit.py [--cap 10MB]

Builds a throwaway database in a temporary directory (the project data is not touched), opens it
with the same settings style as backend/sql_guard.py but a small memory_limit, runs a sort that
must spill, and reports the peak temporary-file usage seen on disk and by DuckDB itself.

Observed with duckdb 1.5.6 on macOS: with --cap 10MB the sort finished without an error in about
0.5 s after writing about 355 MB of temporary files (duckdb_temporary_files() reported 342-350 MB
across runs), the same as with --cap 10GB.
"""
import argparse
import os
import shutil
import tempfile
import threading
import time

import duckdb


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cap", default="10MB", help="max_temp_directory_size to set (default 10MB)")
    args = parser.parse_args()

    workdir = tempfile.mkdtemp(prefix="duckdb-temp-repro-")
    db = os.path.join(workdir, "repro.duckdb")
    try:
        with duckdb.connect(db) as con:
            # About 4 million 64-character strings: far larger than the 50MB memory limit below.
            con.execute("CREATE TABLE big AS SELECT md5(range::VARCHAR) || md5((range + 1)::VARCHAR) AS s "
                        "FROM range(4000000)")

        con = duckdb.connect(db, read_only=True, config={
            "enable_external_access": False,
            "memory_limit": "50MB",
            "threads": 1,
            "max_temp_directory_size": args.cap,
            "lock_configuration": True,
        })
        setting = con.execute("SELECT current_setting('max_temp_directory_size')").fetchone()[0]

        peak = {"on_disk": 0, "duckdb": 0}
        done = threading.Event()
        monitor = con.cursor()

        def watch():
            spill_dir = db + ".tmp"
            while not done.is_set():
                if os.path.isdir(spill_dir):
                    sizes = [os.stat(os.path.join(spill_dir, f)).st_blocks * 512 for f in os.listdir(spill_dir)]
                    peak["on_disk"] = max(peak["on_disk"], sum(sizes))
                try:
                    reported = monitor.execute("SELECT coalesce(sum(size), 0) FROM duckdb_temporary_files()").fetchone()[0]
                    peak["duckdb"] = max(peak["duckdb"], reported)
                except duckdb.Error:
                    pass
                time.sleep(0.01)

        watcher = threading.Thread(target=watch)
        watcher.start()
        start = time.monotonic()
        try:
            con.execute("SELECT s FROM big ORDER BY s").fetchmany(1)
            outcome = "finished without an error"
        except duckdb.Error as error:
            outcome = f"failed: {type(error).__name__}: {str(error).splitlines()[0]}"
        elapsed = time.monotonic() - start
        done.set()
        watcher.join()
        con.close()

        print(f"duckdb {duckdb.__version__}; max_temp_directory_size = {setting} (requested {args.cap})")
        print(f"sort {outcome} in {elapsed:.1f} s")
        print(f"peak temporary files on disk: {peak['on_disk'] / 1e6:,.0f} MB")
        print(f"peak reported by duckdb_temporary_files(): {peak['duckdb'] / 1e6:,.0f} MB")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    main()
