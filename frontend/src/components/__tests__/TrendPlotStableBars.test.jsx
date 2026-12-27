// @vitest-environment jsdom

/*
 * The trend's bars are replaced only when what they show changes.
 *
 * The page rebuilds the buckets, the axis domain and the colour function each time it renders, and it renders
 * for reasons that have nothing to do with the trend. Recharts replaces every bar when it is handed a new
 * array or axis label element, so a bar could vanish between being found and being used. Nothing looks wrong when
 * it happens, which is why the nodes themselves are compared here.
 */

import { afterEach, describe, it, expect } from 'vitest'
import { render, cleanup } from '@testing-library/react'
import TrendPlot from '../TrendPlot.jsx'

afterEach(cleanup)

const plot = ({ scale = 1, selected = 5 } = {}) => (
  <TrendPlot
    data={Array.from({ length: 6 }, (_, i) => ({
      label: `b${i}`, fullLabel: `Bucket ${i}`, bucketStart: `2026-0${i + 1}`, bucketEnd: `2026-0${i + 1}`,
      rangeStart: `2026-0${i + 1}-01`, rangeEnd: `2026-0${i + 1}-15`,
      isSelected: i === selected, plotted: scale * (100 + i * 10),
    }))}
    domain={[0, 200 * scale]}
    average={120 * scale}
    name="Spending"
    formatter={v => String(v)}
    fillOf={bucket => (bucket.isSelected ? 'red' : 'blue')}
    onBucketClick={() => {}}
  />
)
const bars = view => [...view.container.querySelectorAll('.recharts-bar-rectangle')]
const fills = view => bars(view).slice(-6).map(bar => bar.querySelector('path')?.getAttribute('fill'))

describe('the trend plot’s bars', () => {
  it('stay in place through a render that changes nothing', () => {
    const view = render(plot())
    const before = bars(view)
    expect(before).toHaveLength(12)
    view.rerender(plot())
    expect(bars(view).every((bar, i) => bar === before[i])).toBe(true)
  })

  it('follow new figures and a new selection', () => {
    const view = render(plot())
    const shapes = () => bars(view).slice(-6).map(bar => bar.querySelector('path').getAttribute('d'))
    const drawn = shapes()
    view.rerender(plot({ selected: 2 }))
    expect(fills(view)).toEqual(['blue', 'blue', 'red', 'blue', 'blue', 'blue'])
    view.rerender(plot({ scale: 3, selected: 2 }))
    view.rerender(<TrendPlot {...plot({ scale: 3, selected: 2 }).props} domain={[0, 1200]} />)
    expect(shapes()).not.toEqual(drawn)
  })
})
