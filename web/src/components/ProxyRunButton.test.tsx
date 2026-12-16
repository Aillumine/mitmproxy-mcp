import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import ProxyRunButton, { type PendingAction } from './ProxyRunButton';

function render(running: boolean | null, pending: PendingAction = null, sessionExpired = false) {
  return renderToStaticMarkup(
    <ProxyRunButton running={running} pending={pending} sessionExpired={sessionExpired} onToggle={() => {}} />,
  );
}

describe('proxy listener control', () => {
  it('shows only the available action with the matching color class', () => {
    const started = render(true);
    const stopped = render(false);
    expect(started).toContain('class="proxy-run stop">停止</button>');
    expect(stopped).toContain('class="proxy-run">启动</button>');
    for (const html of [started, stopped]) {
      expect(html.match(/<button/g)).toHaveLength(1);
      expect(html).not.toContain('disabled');
    }
  });

  it('prevents clicks until the status is known and while any command is pending', () => {
    expect(render(null)).toContain('disabled="">检测中');
    expect(render(false, 'start')).toContain('disabled="">启动中');
    expect(render(true, 'stop')).toContain('disabled="">停止中');
    expect(render(true, 'system')).toContain('disabled="">停止');
    expect(render(false, null, true)).toContain('disabled="">启动');
  });
});
