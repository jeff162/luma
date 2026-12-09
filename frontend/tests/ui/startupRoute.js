// The app opens `/` on the page it last showed, kept as the `ui.startupRoute` preference, and the specs
// running in parallel share one demo database and so one preference: a spec that loads `/` lands wherever
// another spec last was. Clicking the Dashboard link after the load does not get round it, because a click
// that lands before the preferences arrive is a no-op on `/` and the redirect follows it. Withholding the
// preference from this page's reads makes `/` the dashboard every time.
export async function ignoreStartupRoute(page) {
  await page.route(/\/api\/auth\/preferences(\?|$)/, async route => {
    if (route.request().method() !== 'GET') return route.fallback()
    const response = await route.fetch()
    const body = await response.json()
    delete body.preferences?.['ui.startupRoute']
    return route.fulfill({ response, json: body })
  })
}
