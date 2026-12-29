import { expect, test } from '@playwright/test'
import { removeFixture } from './cleanup.js'

// Runs a picker action and waits for the server to store the category it sets. The cell updates before the
// save lands, so asserting on it alone let a test end with its restore still in flight — and the next test
// then opened the row on the category this one had moved it to.
async function savingCategory(page, action) {
  const saved = page.waitForResponse(response => response.request().method() === 'PATCH'
    && /\/transactions\/[^/]+\/category$/.test(new URL(response.url()).pathname) && response.ok())
  await action()
  await saved
}

const pickCategory = (page, name) => savingCategory(page,
  () => page.locator('[data-picker-row-active]').filter({ hasText: name }).first().click())

// The core daily flow: change a transaction's category via the inline CategoryPicker on the
// transactions page, and confirm it persists. We unit-test the picker in isolation but never the full
// page round-trip. Scoped to one uniquely-named transaction so it can't collide with other specs'
// assertions on the shared demo DB, and restored at the end so the baseline is unchanged for
// parallel/repeat runs.
//
// The savings "Interest Payment" rather than the brokerage "Quarterly Dividend" this used to target:
// that row is deliberately left *uncategorized* by the demo builder — it is what gives the
// uncategorized flows something to work on — so a spec that expects it to arrive with a category is
// asserting against a fixture that says the opposite. This one carries its category from the import.
test('changing a transaction category via the inline picker persists', async ({ page }) => {
  await page.goto('/transactions')
  await page.getByPlaceholder('Search…', { exact: true }).fill('Interest Payment')

  const categoryCell = page.locator('[title="Click to change category"]')
  await expect(categoryCell).toHaveCount(1)
  await expect(categoryCell).toContainText('Interest Income') // carried in from the import

  // Interest Income → Investment (the picker input's placeholder is the current category name).
  await categoryCell.click()
  await page.getByPlaceholder('Interest Income').fill('Investment')
  await pickCategory(page, 'Investment')
  await expect(page.locator('[title="Click to change category"]')).toContainText('Investment')

  // Restore, so the shared demo baseline is unchanged.
  await page.locator('[title="Click to change category"]').click()
  await page.getByPlaceholder('Investment').fill('Interest Income')
  await pickCategory(page, 'Interest Income')
  await expect(page.locator('[title="Click to change category"]')).toContainText('Interest Income')
})

// Creating a category from a row's picker once listed it twice in the page's category list (the picker's
// add and the row save each appended it), so the next search showed the same category several times.
test('a category created from the inline picker is listed once afterwards', async ({ page, request }) => {
  const name = `Picker Created ${Date.now()}`
  await page.goto('/transactions')
  await page.getByPlaceholder('Search…', { exact: true }).fill('Interest Payment')
  const categoryCell = page.locator('[title="Click to change category"]')
  await expect(categoryCell).toHaveCount(1)

  await categoryCell.click()
  await page.getByPlaceholder('Interest Income').fill(name)
  await page.keyboard.press('Enter')
  await page.getByLabel('Choose category group').selectOption({ index: 1 })
  await savingCategory(page, () => page.getByRole('button', { name: 'Create', exact: true }).click())
  await expect(categoryCell).toContainText(name)

  try {
    await categoryCell.click()
    await page.getByPlaceholder(name).fill(name)
    await expect(page.locator('[data-picker-row-active]').filter({ hasText: name })).toHaveCount(1)
    await page.locator('[data-picker-row-active]').filter({ hasText: name }).first().click()
  } finally {
    // Restore the row's category and remove the created one, so the shared demo baseline is unchanged.
    await page.goto('/transactions')
    await page.getByPlaceholder('Search…', { exact: true }).fill('Interest Payment')
    await expect(categoryCell).toHaveCount(1)
    await categoryCell.click()
    await page.getByPlaceholder(name).fill('Interest Income')
    await pickCategory(page, 'Interest Income')
    await expect(categoryCell).toContainText('Interest Income')
    const categories = await (await request.get('/api/categories')).json()
    const created = categories.find(category => category.name === name)
    if (created) {
      await removeFixture(request, `/api/categories/${created.id}`)
      await removeFixture(request, `/api/categories/${created.id}/forever`)
    }
  }
})

// Only a real browser lays the list out and scrolls it under the pointer, which is what once re-ran the
// opening scroll and pulled the list back to the current category on every wheel turn.
test('the open category list stays where it is scrolled, and follows the arrow keys', async ({ page }) => {
  await page.goto('/transactions')
  await page.getByPlaceholder('Search…', { exact: true }).fill('Interest Payment')
  const categoryCell = page.locator('[title="Click to change category"]')
  await expect(categoryCell).toHaveCount(1)
  await categoryCell.click()

  const current = page.locator('[data-picker-row-selected="true"]')
  const highlighted = page.locator('[data-picker-row-active="true"]')
  await expect(current).toBeInViewport()
  await expect(highlighted).toHaveAttribute('data-picker-row-selected', 'true')

  // The pointer rests on the list throughout, so rows pass beneath it as the list scrolls.
  await current.hover()
  await page.mouse.wheel(0, 600)
  await expect(current).not.toBeInViewport()
  await page.mouse.move(...await page.evaluate(() => {
    const row = [...document.querySelectorAll('[data-picker-row-active]')].find(el => {
      const box = el.getBoundingClientRect()
      return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2)?.closest('[data-picker-row-active]') === el
    })
    const box = row.getBoundingClientRect()
    return [box.x + box.width / 2, box.y + box.height / 2]
  }))
  await expect(highlighted).toHaveAttribute('data-picker-row-selected', 'false')
  await expect(current).not.toBeInViewport()

  const position = () => page.locator('[data-picker-row-active]').evaluateAll(
    rows => rows.findIndex(row => row.dataset.pickerRowActive === 'true'))
  const start = await position()
  for (let step = 1; step <= 25; step += 1) {
    await page.keyboard.press('ArrowDown')
    await expect.poll(position).toBe(start + step)
  }
  await expect(highlighted).toBeInViewport({ ratio: 0.9 })
  await page.keyboard.press('Escape')
})
