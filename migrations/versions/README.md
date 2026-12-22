# Migrations

The schema baseline is the models in `app/models`, not a migration file.

* `python manage.py init-db` on a database without migration history (a new install, or one
  built by `DB_AUTO_CREATE=true`) creates every missing table from the models and then runs
  `alembic stamp head`, so it counts as fully migrated.
* A schema change to an existing table needs a migration: change the model, then
  `python manage.py db revision -m "what changed"`, read the generated file, and apply it with
  `python manage.py init-db` (it runs `alembic upgrade head` once a history exists).
* Embedding size changes (`EMBEDDING_DIM`) are handled by `scripts/reembed.py --rebuild`, which
  retypes the vector columns and re-embeds the rows.
