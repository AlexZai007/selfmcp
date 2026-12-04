"""restic backups and the data side of a restore (ARCH §14.2; ADR 0074 #4, ADR 0078).

``plan`` (what a run needs, read from stdin), ``restic`` (``ResticRepo``, the real
``BackupRepo``), ``pg`` (``PgDumpCli``, the real ``PgDumper``), ``job`` (nightly backup and
weekly check -> ``BackupRun``), ``restore`` (fetch, verify, files, volumes, database),
``cli`` (``python -m selfmcp_updater.backup``).
"""
