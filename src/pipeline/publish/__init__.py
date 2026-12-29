"""Publishing the pipeline's results to MongoDB Atlas for the public site.

The scheduled job (scripts/cron_sweep.py) keeps SQLite as its working database and
uses this package to (a) carry that database between runs, bounded in size, and
(b) write the read model the public API (pipeline.publicapi) serves.
"""
