'use client';

import Link from '@/components/Link';
import { useTitlePreference, getDisplayTitle, getEntityDisplayName } from '@/lib/title-preference';
import { NSFWImage } from '@/components/NSFWImage';
import { getCoverSrc } from '@/lib/vndb-image-cache';
import { useImageFade } from '@/hooks/useImageFade';
import { stripBBCode } from '@/lib/bbcode';
import type { GroupReadCardData } from '@/lib/events';

const DAY_MS = 86_400_000;

function formatUtcDateRange(startIso: string | null, endIso: string | null, includeYear: boolean): string | null {
  if (!startIso) return null;
  const start = new Date(startIso);
  if (Number.isNaN(start.getTime())) return null;
  const end = endIso ? new Date(endIso) : null;
  const endValid = end && !Number.isNaN(end.getTime()) ? end : null;

  const opts: Intl.DateTimeFormatOptions = { month: 'short', day: 'numeric', timeZone: 'UTC' };
  if (!endValid) {
    return start.toLocaleDateString('en-US', includeYear ? { ...opts, year: 'numeric' } : opts);
  }
  const crossYear = start.getUTCFullYear() !== endValid.getUTCFullYear();
  const startStr = start.toLocaleDateString('en-US', crossYear ? { ...opts, year: 'numeric' } : opts);
  const endStr = endValid.toLocaleDateString(
    'en-US',
    includeYear || crossYear ? { ...opts, year: 'numeric' } : opts,
  );
  return `${startStr} – ${endStr}`;
}

function formatCompactDuration(seconds: number): string {
  const totalMins = Math.floor(Math.max(0, seconds) / 60);
  const hours = Math.floor(totalMins / 60);
  const mins = totalMins % 60;
  if (hours > 0 && mins > 0 && hours < 10) return `${hours}h ${mins}m`;
  if (hours > 0) return `${hours.toLocaleString()}h`;
  return `${mins}m`;
}

function formatCompactChars(chars: number): string {
  if (chars >= 1_000_000) return `${(chars / 1_000_000).toFixed(1).replace(/\.0$/, '')}M chars`;
  if (chars >= 1_000) return `${Math.round(chars / 1_000).toLocaleString()}k chars`;
  return `${chars.toLocaleString()} chars`;
}

function computeWindowTiming(
  startIso: string | null,
  endIso: string | null,
  nowMs: number,
): { pct: number; statusText: string | null } {
  if (!startIso || !endIso) return { pct: 0, statusText: null };
  const startMs = new Date(startIso).getTime();
  const endMs = new Date(endIso).getTime();
  if (Number.isNaN(startMs) || Number.isNaN(endMs) || endMs <= startMs) {
    return { pct: 0, statusText: null };
  }

  if (nowMs < startMs) {
    const daysUntil = Math.ceil((startMs - nowMs) / DAY_MS);
    return {
      pct: 0,
      statusText: daysUntil <= 1 ? 'Starting soon' : `Starts in ${daysUntil}d`,
    };
  }

  const total = endMs - startMs;
  const elapsed = Math.min(total, Math.max(0, nowMs - startMs));
  const pct = Math.min(100, Math.max(0, Math.round((elapsed / total) * 100)));
  const remainingDays = Math.ceil((endMs - nowMs) / DAY_MS);
  if (remainingDays <= 0) {
    return { pct: 100, statusText: 'Ends today' };
  }
  return {
    pct,
    statusText: remainingDays === 1 ? '1 day left' : `${remainingDays} days left`,
  };
}

export function EmptyGroupReadCard() {
  return (
    <div className="panel h-full flex flex-col p-5 pt-7 md:p-6 md:pt-7">
      <h3 className="nameplate dg-plate">Group Read</h3>
      <p className="text-sm text-[color:var(--text-faint)] mb-3">
        No active group read right now. Join the club on Discord to nominate and vote on the next visual novel.
      </p>
      <Link href="/join/" className="sec-more mt-auto">
        Join Discord
        <span aria-hidden>&rarr;</span>
      </Link>
    </div>
  );
}

/**
 * Home-page card for the duration-based Group Read system (Muramasa + Hikaru).
 */
export function GroupReadCard({
  item,
  variant = 'active',
  wide = false,
  nowMs,
}: {
  item: GroupReadCardData;
  variant?: 'active' | 'recent';
  wide?: boolean;
  nowMs?: number;
}) {
  const { preference } = useTitlePreference();
  const { onLoad, shimmerClass, fadeClass } = useImageFade();

  const { vn } = item;
  const numericId = (vn.id || '').replace(/\D/g, '');
  const vnUrl = `/vn/${numericId}/`;
  const displayTitle = getDisplayTitle(
    { title: vn.title, title_jp: vn.title_jp, title_romaji: vn.title_romaji },
    preference,
  );
  const imageUrl = getCoverSrc(vn.image_url, { width: 256 });
  const description = vn.description ? stripBBCode(vn.description).replace(/\n+/g, ' ').trim() : null;
  const developers = (vn.developers ?? []).map((d) => getEntityDisplayName(d, preference));
  // The home page carries no reveal control, so a tag is eligible only when it is
  // free of a spoiler flag and outside the sexual category.
  const tags = (vn.tags ?? []).filter((t) => t.spoiler === 0 && t.category !== 'ero');

  const plateLabel =
    variant === 'recent'
      ? item.cycle_number != null
        ? `Last Group Read #${item.cycle_number}`
        : 'Last Group Read'
      : item.cycle_number != null
        ? `Group Read #${item.cycle_number}`
        : 'Group Read';

  const dateRange = formatUtcDateRange(item.start_at, item.end_at, variant === 'recent');
  const timing =
    variant === 'active'
      ? computeWindowTiming(item.start_at, item.end_at, nowMs ?? new Date(item.start_at ?? 0).getTime())
      : { pct: 100, statusText: 'Completed' };

  const metaBits: string[] = [];
  if (dateRange) metaBits.push(dateRange);
  if (item.duration_days != null) metaBits.push(`${item.duration_days} days`);
  if (timing.statusText) metaBits.push(timing.statusText);
  if (item.estimated_hours != null && item.estimated_hours > 0) {
    metaBits.push(`~${Math.round(item.estimated_hours)}h est.`);
  }

  const prog = item.progress;
  const hasProgress =
    prog != null &&
    (prog.participant_count > 0 || prog.completed_count > 0 || prog.total_logs > 0);
  const progressBits: string[] = [];
  if (hasProgress && prog) {
    progressBits.push(`${prog.participant_count} ${prog.participant_count === 1 ? 'reader' : 'readers'}`);
    if (prog.completed_count > 0) {
      progressBits.push(`${prog.completed_count} finished`);
    }
    if (prog.total_duration_seconds > 0) {
      progressBits.push(`${formatCompactDuration(prog.total_duration_seconds)} logged`);
    }
    if (prog.total_characters > 0) {
      progressBits.push(formatCompactChars(prog.total_characters));
    }
  }

  return (
    <div className="panel h-full p-5 pt-7 md:p-6 md:pt-7">
      <h3 className="nameplate dg-plate">{plateLabel}</h3>
      <div className="flex flex-col sm:flex-row gap-5 md:gap-6 h-full">
        {/* Cover */}
        <Link href={vnUrl} className="shelf-item shrink-0 self-center sm:self-start">
          <span className="shelf-art w-[140px] sm:w-[160px] md:w-[180px]">
            <div className={shimmerClass} />
            {imageUrl ? (
              <NSFWImage
                src={imageUrl}
                alt={vn.title}
                imageSexual={vn.image_sexual ?? null}
                vnId={vn.id}
                className={`absolute inset-0 w-full h-full object-cover transition-opacity duration-200 ${fadeClass}`}
                loading="lazy"
                onLoad={onLoad}
              />
            ) : (
              <div className="absolute inset-0 bg-[color:var(--surface-inset)]" />
            )}
          </span>
        </Link>

        {/* Info */}
        <div className="flex flex-col min-w-0 flex-1">
          {metaBits.length > 0 && (
            <div className="mb-1.5 font-mono text-xs text-[color:var(--text-faint)]">
              {metaBits.join(' · ')}
            </div>
          )}

          {variant === 'active' && item.start_at && item.end_at && (
            <div
              className="mb-2.5 h-1 w-full max-w-sm rounded-full bg-[color:var(--rule)] overflow-hidden"
              role="progressbar"
              aria-valuenow={timing.pct}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-label="Group read window elapsed"
            >
              <div
                className="h-full rounded-full bg-[color:var(--ai)] dark:bg-[color:var(--kohaku)] transition-all duration-300"
                style={{ width: `${timing.pct}%` }}
              />
            </div>
          )}

          {/* Title */}
          <Link href={vnUrl} className="pick-title">
            <h3 className="line-clamp-2">{displayTitle}</h3>
          </Link>

          {/* Rating + Developer */}
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 mt-2 text-sm text-[color:var(--nezu)]">
            {vn.rating != null && vn.votecount != null && (
              <span className="inline-flex items-baseline gap-1.5">
                <span className="font-mono font-medium tabular-nums text-[color:var(--ink)]">
                  {vn.rating.toFixed(2)}
                </span>
                <span className="text-xs">({vn.votecount.toLocaleString()} votes)</span>
              </span>
            )}
            {developers.length > 0 && <span className="truncate">{developers.slice(0, 2).join(', ')}</span>}
          </div>

          {/* Club reading progress */}
          {progressBits.length > 0 && (
            <div className="mt-2 font-mono text-xs text-[color:var(--nezu)]">
              {progressBits.join(' · ')}
            </div>
          )}

          {/* Description */}
          {description && (
            <p
              className={`text-sm text-[color:var(--text-secondary)] mt-2 leading-relaxed ${
                wide ? 'line-clamp-3' : 'line-clamp-2'
              }`}
            >
              {description}
            </p>
          )}

          {/* Tags */}
          {tags.length > 0 && (
            <div className="flex flex-wrap gap-1.5 mt-3">
              {tags.slice(0, wide ? 6 : 4).map((tag) => (
                <span
                  key={tag.name}
                  className="px-2 py-0.5 rounded-xs text-xs border border-[color:var(--rule)] text-[color:var(--nezu)]"
                >
                  {tag.name}
                </span>
              ))}
            </div>
          )}

          {/* CTA */}
          <Link
            href={vnUrl}
            aria-label={`View details for ${displayTitle}`}
            className="sec-more mt-3 md:mt-auto pt-1"
          >
            View details
            <span aria-hidden>&rarr;</span>
          </Link>
        </div>
      </div>
    </div>
  );
}
