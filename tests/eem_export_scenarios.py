"""
Browser scenarios for the EEM / 77 K spectra export tests (Playwright).

Shared by tests/e2e/test_eem_export_v2.py and by the script that pinned the
pre-migration export (tests/golden/eem_export_baseline.json), so the "before" and
"after" workbooks come from exactly the same page state.

Scenarios (all start from "Try with example data", 9 Jasco 77 K EEM files):
* s77k_default : the example as loaded (77 K mode, default settings, no groups).
* s77k_full    : + three groups (A/B/C, 3 samples each), Gaussian batch fits for
                 every visible excitation preset, PARAFAC (3 components, 2 restarts;
                 the server seeds its RNG, so the result is deterministic).
* sRT          : room-temperature mode (RT defaults: Ex 440/620, Em 657/685/705/730).
"""

GROUPS = ['A', 'A', 'A', 'B', 'B', 'B', 'C', 'C', 'C']
SCENARIOS = ('s77k_default', 's77k_full', 'sRT')


def open_page(page):
    page.goto('/EEM', wait_until='domcontentloaded', timeout=60000)
    page.wait_for_function("typeof loadExampleData === 'function'", timeout=60000)
    # The fixed cookie banner can cover the export buttons; dismiss it as a user would.
    banner = page.locator('#cookie-consent-banner')
    try:
        banner.wait_for(state='visible', timeout=3000)
        page.locator('#cookie-got-it-btn').click()
    except Exception:
        pass


def load_example(page):
    page.locator("button[onclick='loadExampleData(this)']").first.click()
    page.wait_for_function("eemData && eemData.files && eemData.files.length === 9",
                           timeout=120000)


def assign_groups(page, labels=GROUPS):
    page.evaluate(
        """(labels) => {
            eemData.files.forEach((f, i) => { if (labels[i]) groups[f] = labels[i]; });
            renderGroupsTab();
        }""", list(labels))


def run_gauss_batch(page):
    page.evaluate("runDeconvBatchAll()")
    page.wait_for_function(
        "(document.getElementById('deconv-fitall-all-progress') || {}).textContent"
        " && document.getElementById('deconv-fitall-all-progress').textContent.indexOf('All done') === 0",
        timeout=180000)


def run_parafac(page, rank=3, restarts=2):
    page.evaluate(
        """([rank, restarts]) => {
            document.getElementById('par-rank-slider').value = rank;
            document.getElementById('par-restarts-slider').value = restarts;
            parafacResults = null;
            runParafac();
        }""", [rank, restarts])
    page.wait_for_function("parafacResults && parafacResults.n_components > 0", timeout=240000)


def run_scenario(page, name):
    """Bring the page into the state of scenario `name`."""
    assert name in SCENARIOS, name
    open_page(page)
    if name == 'sRT':
        page.evaluate("switchAnalysisMode('RT')")
    load_example(page)
    if name == 's77k_full':
        assign_groups(page)
        run_gauss_batch(page)
        run_parafac(page)
