"""The public, read-only API (Render). Reads only what pipeline.publish wrote to Atlas.

Kept free of SQLAlchemy, pandas and the pipeline itself so it starts quickly and fits
the free instance; install requirements-api.txt, nothing else.
"""
