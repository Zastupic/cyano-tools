Create a new CyanoTools analysis blueprint.

Tool name: $ARGUMENTS

1. Create website/$ARGUMENTS.py with:
   - Blueprint named after the tool
   - GET route serving the template
   - POST API route with basic file-upload handling (no csrf.exempt needed when called with
     fetch from a page extending base.html: its fetch wrapper adds the CSRF token)
   - safe_cache_key() for any user filenames
2. Create website/templates/$ARGUMENTS.html extending base.html
   with the standard card layout and file input. Follow .claude/rules/tool_ui.md (page skeleton,
   upload steps with device gallery, settings bar after the analysis, help text per control)
3. Create website/static/js_$ARGUMENTS.js with:
   - loadExampleData() pattern (see PBR reference implementation)
   - Basic Plotly chart placeholder
4. In website/__init__.py:
   - Add import: from .$ARGUMENTS import <bp>
   - Add: app.register_blueprint(<bp>, url_prefix='/')
   - Add GET path to TRACKED_PATHS
5. Add a smoke test in tests/test_smoke.py for the new endpoint, a pytest marker in
   pyproject.toml and its scope line in .claude/rules/testing.md
5b. Site wiring (find each by grepping for an existing tool, e.g. `pbr_analysis`):
   - website/settings.py PAGE_NAMES (page-view stats name)
   - website/github_updates.py TOOL_FILES + TOOL_ADDED_DATES ("New"/"Updated" badges)
   - website/templates/home.html: tile in its category (thumbnail in static/images/), the
     "Detailed tools description" accordion, FAQ1 (file formats), FAQ2 (analysis types), meta
   - website/templates/base.html: navbar entry, meta description/keywords, JSON-LD featureList
   - website/static/sitemap.xml, README.md, CITATION.cff (abstract/keywords)
   - Excel export: build a spec for CyanoExport (js_export_common.js, .claude/docs/export_format.md)
6. Run: pytest -m "smoke or infrastructure" tests/ -v
7. Verify node --check on the new JS file
