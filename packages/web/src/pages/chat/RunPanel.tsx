/** 「今回使った製品」パネル(AGC-02・specs/21 §5)。
 *  図(Mermaid)とカードはサーバが実行トレースから決定的に作ったものをそのまま描く。
 *  ここで製品の説明を組み立てたり補ったりしない。 */
import { Md } from '../../components/markdown'
import { usePrefs } from '../../prefs'
import type { RunSummary } from './types'

function seconds(ms: number | null): string {
  if (ms == null) return ''
  return ms < 1000 ? `${ms}ms` : `${(ms / 1000).toFixed(1)}s`
}

export function RunPanel({ run }: { run: RunSummary }) {
  const { t } = usePrefs()
  return (
    <details className="mt-3 rounded-rw border border-line bg-bg px-3 py-2 text-xs" open>
      <summary className="cursor-pointer font-semibold text-ink">
        {t('chat.run.title')}（{run.cards.map((c) => c.label).join(' / ')}）
      </summary>
      <div className="mt-2">
        <Md>{'```mermaid\n' + run.mermaid + '\n```'}</Md>
      </div>
      <div className="mt-2 grid gap-2 sm:grid-cols-2">
        {run.cards.map((c) => (
          <div key={c.id} className="rounded-rw border border-line bg-surface p-2.5">
            <div className="flex items-baseline justify-between gap-2">
              <span className="font-semibold text-ink">{c.label}</span>
              {c.duration_ms != null && (
                <span className="text-ink-muted">{seconds(c.duration_ms)}</span>
              )}
            </div>
            <p className="mt-1 text-ink">{c.one_liner}</p>
            <p className="mt-1 text-ink-muted">
              {t('chat.run.role')}: {c.role}
            </p>
            {c.strengths.length > 0 && (
              <ul className="mt-1 list-disc pl-4 text-ink-muted">
                {c.strengths.map((s) => (
                  <li key={s}>{s}</li>
                ))}
              </ul>
            )}
            {c.demo_limits && (
              <p className="mt-1 text-ink-muted">
                {t('chat.run.limits')}: {c.demo_limits}
              </p>
            )}
            {c.doc_url && (
              <a
                href={c.doc_url}
                target="_blank"
                rel="noreferrer"
                className="mt-1 inline-block text-action underline"
              >
                {t('chat.run.docs')}
              </a>
            )}
          </div>
        ))}
      </div>
    </details>
  )
}
