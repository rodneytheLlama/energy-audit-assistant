"""Verified plain-English daily summaries.

facts.py      builds the fact sheet (the only numbers a writer may use) from the database
schema.py     the fixed JSON fields, as JSON Schema + a dependency-free validator
providers.py  the writers: deterministic template, Claude (Messages API), simulated test writer
verify.py     checks every number and reference in a summary against the database
engine.py     generate -> verify -> retry with feedback -> fall back -> store
"""
