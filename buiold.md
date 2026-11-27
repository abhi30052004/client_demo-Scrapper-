# Pre-Phase 3: Website Content Loading and Pagination Audit

Project: Universal Website Screenshot Capture Application

Inspect the existing implementation before starting Phase 3.

## Objective

Verify whether the existing application correctly supports:

1. Long scrolling and infinite scroll.
2. Lazy-loaded content.
3. Load More / Show More buttons.
4. Next-page and numbered pagination.

## Step 1: Inspect existing implementation

Inspect:
- `backend/app/browser.py`
- `backend/app/capture.py`
- `backend/app/main.py`
- `backend/app/config.py`
- `backend/app/database.py`
- Existing frontend capture settings and execution details.
- Existing tests in `backend/tests/`.

Identify exactly which mechanisms are implemented, partially implemented, or missing.

Do not assume that scrolling or full-page screenshots mean pagination is supported.

## Step 2: Verify actual behavior

Use controlled test websites to verify the mechanisms.

Test:
- A long page with lazy-loaded images/content.
- A page with a Load More button.
- A page with Next-page or numbered pagination.
- An infinite-scroll page, if a suitable test page is available.

Verify:
- Whether new content actually loads.
- Whether the browser waits for content to appear.
- Whether newly loaded content is included in screenshots.
- Whether scrolling stops safely.
- Whether pagination pages are captured.
- Whether screenshots and metadata are saved correctly.

Do not bypass CAPTCHA, Cloudflare, authentication, or other access restrictions.

## Step 3: Implement missing functionality

After the audit, implement only missing or incomplete functionality.

Requirements:

**Long scrolling and lazy loading**
- Scroll in controlled increments.
- Wait for newly loaded content.
- Detect when the page has stopped growing.
- Support configurable maximum scroll steps and timeout.
- Avoid infinite loops.

**Load More**
- Detect common Load More / Show More buttons.
- Click only visible, enabled, appropriate content-loading controls.
- Wait for new content after clicking.
- Repeat with a configurable click limit.
- Stop when no new content appears or the limit is reached.

**Pagination**
- Detect common Next and numbered pagination controls.
- Navigate to subsequent pages within the same website.
- Capture each successfully visited page.
- Avoid repeated pages and navigation loops.
- Use configurable maximum page count.
- Preserve the original starting URL and execution ID.
- Save page screenshots and metadata in the existing execution folder without overwriting previous screenshots.

## Step 4: Frontend controls

If these options are not already available, add simple capture settings:

- Enable long scrolling.
- Enable Load More.
- Enable pagination.
- Maximum scroll steps.
- Maximum Load More clicks.
- Maximum pagination pages.

Use sensible defaults and avoid making the form complicated.

## Step 5: Safety and compatibility

- Keep the implementation universal; do not hardcode Three UK, Uswitch, Virgin Media, or Currys selectors.
- Preserve existing viewport and full-page screenshot behavior.
- Preserve the existing storage structure and execution metadata compatibility.
- Keep backend changes within the existing five core files.
- Put all tests inside `backend/tests/`.
- Do not run the complete pytest suite.
- Do not start Phase 3 features yet.

## Final report

Provide:
1. Existing functionality found.
2. Missing or partially implemented functionality.
3. Files modified.
4. How each mechanism was verified.
5. Focused test results.
6. Any limitations, especially websites that require custom interaction.
7. Exact commands to run the application.

Do not claim a feature works unless it has been verified.