<script>
import { defineAsyncComponent, defineComponent, h } from 'vue'
import { Send } from '@lucide/vue'
import { widgetCatalog } from '@/shared/lib/widgetCatalog'
import { diagramViewport } from '@/shared/lib/widgetSvg'
import WidgetDataView from './WidgetDataView.vue'
import WidgetImage from './WidgetImage.vue'

// 图表包加载失败时仍有完整数据。绘制过程的异常由图表自身处理。
const WidgetChart = defineAsyncComponent(() =>
  import('./WidgetChart.vue').catch(() => ({
    props: ['node'],
    render() {
      return h(WidgetDataView, { node: this.node })
    }
  }))
)

const layouts = { Stack: 'div', Row: 'div', Grid: 'div', Box: 'div' }
const textTags = {
  Heading: 'h3',
  Text: 'p',
  Caption: 'p',
  Badge: 'span',
  Strong: 'strong',
  Ins: 'ins',
  Del: 'del',
  Highlight: 'mark'
}
const shapes = {
  svg: 'svg',
  g: 'g',
  path: 'path',
  line: 'line',
  rect: 'rect',
  circle: 'circle',
  ellipse: 'ellipse',
  polygon: 'polygon',
  polyline: 'polyline',
  text: 'text'
}
const svgNames = { strokeWidth: 'stroke-width', textAnchor: 'text-anchor' }
const paints = {
  primary: 'var(--widget-accent)',
  secondary: 'var(--widget-diagram-secondary)',
  muted: 'var(--widget-muted)',
  tint: 'var(--widget-tint)',
  none: 'none'
}

/** 仅映射图元目录声明的几何属性，主题和缩放策略由前端提供。 */
function drawShape(node) {
  if (typeof node === 'string') return node
  const attrs = {}
  for (const key of widgetCatalog[node.type].props) {
    const value = node[key]
    if (value === undefined) continue
    attrs[svgNames[key] || key] = key === 'fill' || key === 'stroke' ? paints[value] : value
  }
  if (node.type === 'svg') {
    attrs.role = 'img'
    attrs.preserveAspectRatio = 'xMidYMid meet'
    Object.assign(attrs, diagramViewport(node.viewBox))
  }
  return h(shapes[node.type], attrs, node.children?.map(drawShape))
}

export default defineComponent({
  name: 'WidgetNode',
  props: {
    node: { type: Object, required: true },
    disabled: Boolean
  },
  emits: ['action', 'preview'],
  setup(props, { emit }) {
    /** 已校验的组件树只创建固定元素，不把 JSX 属性传给 DOM。 */
    function draw(node, parent) {
      if (typeof node === 'string') return node
      const { type, children } = node
      const childNodes = () => children?.map((child) => draw(child, type))
      if (Object.hasOwn(layouts, type)) {
        const classes = [`widget-${type.toLowerCase()}`, `widget-gap-${node.gap || 'md'}`]
        if (type === 'Box' && node.tone === 'subtle') classes.push('widget-subtle')
        const style = type === 'Grid' ? { '--columns': node.columns } : undefined
        return h(layouts[type], { class: classes, style }, childNodes())
      }
      if (Object.hasOwn(textTags, type)) {
        const tag = type === 'Caption' && parent === 'Figure' ? 'figcaption' : textTags[type]
        return h(tag, { class: `widget-${type.toLowerCase()}` }, childNodes())
      }
      switch (type) {
        case 'Divider':
          return h('hr', { class: 'widget-divider' })
        case 'Figure':
          return h('figure', { class: 'widget-figure' }, childNodes())
        case 'svg':
          return h('div', { class: 'widget-diagram' }, [drawShape(node)])
        case 'Image':
        case 'Layer': {
          const image = type === 'Layer' ? children[0] : node
          return h(WidgetImage, {
            node: image,
            pins: type === 'Layer' ? children.slice(1) : undefined,
            onPreview: () => emit('preview', image)
          })
        }
        case 'Chart':
          return h(WidgetChart, { node })
        case 'Metric':
        case 'Progress':
        case 'Table':
        case 'Timeline':
          return h(WidgetDataView, { node })
        case 'Button': {
          const text = children[0]
          return h(
            'button',
            {
              class: 'widget-button',
              type: 'button',
              title: '发送到当前对话',
              'aria-description': '发送到当前对话',
              disabled: props.disabled,
              onClick: () => {
                if (!props.disabled) emit('action', { type: 'send_message', text })
              }
            },
            [h('span', text), h(Send, { size: 15, 'aria-hidden': true })]
          )
        }
      }
    }
    return () => draw(props.node)
  }
})
</script>

<style lang="less">
.yuxi-widget,
.yk-markdown-preview .yuxi-widget {
  .widget-gap-sm {
    --widget-gap: 6px;
  }
  .widget-gap-md {
    --widget-gap: 12px;
  }
  .widget-gap-lg {
    --widget-gap: 20px;
  }

  .widget-stack,
  .widget-row,
  .widget-grid,
  .widget-box {
    display: flex;
    flex-direction: column;
    min-width: 0;
    gap: var(--widget-gap);

    > * {
      box-sizing: border-box;
      min-width: 0;
      max-width: 100%;
    }
  }
  .widget-row {
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
  }
  .widget-row > .widget-badge,
  .widget-row > .widget-button {
    align-self: center;
  }
  .widget-grid > .widget-box {
    align-self: stretch;
  }
  .widget-grid {
    display: grid;
    align-items: start;
    // 桌面正文宽 736px，可并排放四个指标。嵌套时按可用空间减列。
    --column-width: calc((100% + var(--widget-gap)) / var(--columns) - var(--widget-gap));
    grid-template-columns: repeat(
      auto-fit,
      minmax(min(100%, max(160px, var(--column-width))), 1fr)
    );
  }
  .widget-subtle {
    padding: 16px;
    background: var(--widget-subtle);
    border-radius: var(--radius-dialog);
  }
  .widget-heading {
    margin: 0;
    font-size: 16px;
    font-weight: 600;
    line-height: 1.5;
  }
  .widget-text,
  .widget-caption {
    margin: 0;
    line-height: 1.7;
  }
  .widget-caption {
    font-size: 13px;
    color: var(--widget-muted);
  }
  .widget-strong {
    font-weight: 600;
  }
  .widget-ins,
  .widget-del,
  .widget-highlight {
    padding: 1px 3px;
    border-radius: 3px;
    box-decoration-break: clone;
  }
  .widget-ins {
    background: var(--color-success-50);
    color: var(--color-success-900);
    text-decoration: underline;
    text-underline-offset: 3px;
  }
  .widget-del {
    background: var(--color-error-50);
    color: var(--color-error-900);
    text-decoration: line-through;
  }
  .widget-del + .widget-ins {
    margin-inline-start: 3px;
  }
  .widget-highlight {
    color: inherit;
    background: var(--color-warning-100);
  }
  .widget-badge {
    width: fit-content;
    align-self: flex-start;
    padding: 2px 8px;
    font-size: 12px;
    border-radius: 6px;
    color: var(--gray-700);
    background: var(--gray-100);
  }
  .widget-divider {
    border: none;
    margin: 0;
    width: 100%;
    border-top: 1px solid var(--widget-border);
  }
  .widget-figure {
    margin: 0;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .widget-diagram {
    overflow: auto;
    max-width: 100%;
    max-height: 75vh;
    svg {
      width: 100%;
      display: block;
      height: auto;
      max-height: 1400px;
      margin-inline: auto;
      fill: currentColor;
      /* 让底下的刻度线避开字形，保留分组继承的颜色和显式描边。 */
      > text:not([fill]):not([stroke]) {
        paint-order: stroke fill;
        stroke: var(--widget-surface);
        stroke-width: 0.22em;
        stroke-linejoin: round;
      }
    }
  }
  .widget-button {
    display: inline-flex;
    gap: 8px;
    align-items: center;
    align-self: flex-start;
    width: fit-content;
    max-width: 100%;
    min-height: 34px;
    padding: 6px 12px;
    border: 1px solid var(--widget-border);
    border-radius: 9px;
    color: var(--gray-800);
    background: var(--widget-surface);
    font: inherit;
    font-size: 13px;
    font-weight: 500;
    text-align: start;
    cursor: pointer;
    svg {
      flex-shrink: 0;
      color: var(--widget-accent);
    }
    span {
      min-width: 0;
    }
    &:hover:not(:disabled) {
      color: var(--widget-accent);
      background: var(--widget-tint);
    }
    &:disabled {
      opacity: 0.55;
      cursor: not-allowed;
    }
    &:focus-visible {
      outline: 2px solid var(--widget-accent);
      outline-offset: 2px;
    }
  }
}
</style>
