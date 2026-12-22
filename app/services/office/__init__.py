"""Built-in office suite: documents (.edoc), spreadsheets (.esheet) and presentations (.eslides).

Modules
* ``model``    - the native JSON formats (documented there), themes, layouts, validation, new-file factories.
* ``formula``  - spreadsheet formula engine (mirrored in static/js/office/formula.js): references to other sheets,
                 lookups, workbook-wide recalculation and row/column rewriting on every sheet.
* ``store``    - versioned, all-or-nothing saves into the workspace (WorkspaceFile + encrypted FileVersion);
                 delegates to ``app.services.file_ops`` when the files module provides it; autosave bursts
                 coalesce into one version.
* ``docx_io`` / ``xlsx_io`` / ``pptx_io`` - export to / import from Word, Excel (native charts) and PowerPoint.
* ``ai``       - strict JSON specs (``"done": true`` required), prompts within the 8K context, spec -> native
                 conversion and atomic edit batches.
* ``flux``     - FLUX backgrounds / images through the model manager (optional feature).
* ``jobs``     - queue handlers ``office.create``, ``office.edit`` (FLUX / workspace pictures for picture ops),
                 ``office.background`` (one picture, or up to 4 candidates via the media images service).

The HTTP API lives in ``app/routers/office.py``, the agent tools in ``app/skills/office_tools.py`` and the
``document-creator`` skill handler in ``app/skills/handlers/document_creator.py``.
"""
