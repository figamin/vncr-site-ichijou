import Link from '@/components/Link';
import { changelogEntries, formatChangelogDay, PROJECT_META } from '@/lib/changelog-data';

// Server component: renders the latest changelog entries compactly inside the hero box.
export function WhatsNewSection() {
  const latest = [...changelogEntries]
    .sort((a, b) => b.date.localeCompare(a.date))
    .slice(0, 3);

  return (
    <div className="tb-whats-new on-box" aria-labelledby="whats-new">
      <div className="tb-wn-head">
        <h2 id="whats-new" className="tb-wn-label">
          What&apos;s new
        </h2>
        <Link href="/changelog/" className="tb-wn-more">
          All updates <span aria-hidden>&rarr;</span>
        </Link>
      </div>
      <div className="tb-wn-grid">
        {latest.map((entry) => (
          <Link
            key={`${entry.date}-${entry.title}`}
            href="/changelog/"
            className="tb-wn-item"
          >
            <div className="flex items-center gap-2">
              <span className={PROJECT_META[entry.project].chip}>
                {PROJECT_META[entry.project].label}
              </span>
              <time dateTime={entry.date} className="tb-wn-date ml-auto">
                {formatChangelogDay(entry.date)}
              </time>
            </div>
            <h3 className="tb-wn-title line-clamp-1">{entry.title}</h3>
            <p className="tb-wn-desc line-clamp-2">{entry.description}</p>
          </Link>
        ))}
      </div>
    </div>
  );
}
