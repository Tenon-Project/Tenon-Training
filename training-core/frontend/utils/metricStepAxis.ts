type MetricPoint = readonly [number, number] | readonly number[]

/** Use the real plotted step extent rather than ECharts nice-number expansion. */
export function metricStepAxis(series: readonly (readonly MetricPoint[])[]) {
  let minimum = Infinity, maximum = -Infinity
  for (const points of series) {
    for (const point of points) {
      const step = point[0]
      if (!Number.isFinite(step)) continue
      minimum = Math.min(minimum, step!)
      maximum = Math.max(maximum, step!)
    }
  }

  if (!Number.isFinite(minimum)) {
    minimum = 0
    maximum = 1
  } else if (minimum === maximum) {
    // A single real point needs a nonzero axis span, not synthesized data.
    minimum = minimum >= 0 ? Math.max(0, minimum - 1) : minimum - 1
    maximum += 1
  }

  return {
    type: 'value' as const,
    name: 'step',
    min: minimum,
    max: maximum,
    minInterval: 1,
    axisLabel: {
      showMinLabel: true,
      showMaxLabel: true,
      hideOverlap: true,
      formatter: (value: number): string => String(value),
    },
  }
}
