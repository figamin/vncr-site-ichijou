/**
 * Server-side fetching for the club calendar (events).
 * Uses Next.js ISR for automatic revalidation.
 */

import { getBackendUrlOptional } from './config';
import { getVNForMetadata } from './vndb-server';
import type { VNDetail } from './vndb-stats-api';

export type EventType = 'group_read' | 'vn_of_month' | 'vn_of_season' | 'movie_night' | 'roudoku' | 'custom' | string;

export interface EventItem {
  id: number;
  event_type: EventType;
  title: string;
  title_jp?: string | null; // Japanese title variant (shown when title pref = japanese)
  title_romaji?: string | null; // romanized/English title variant
  description: string | null;
  start_at: string; // ISO 8601 (UTC)
  end_at: string | null;
  all_day: boolean;
  image_url: string | null; // safe-for-metadata cover (null for NSFW); used in JSON-LD
  cover_url?: string | null; // blur-capable cover for the site (present even for NSFW)
  image_sexual?: number | null; // NSFW score; >= 1.5 is blurred
  url: string | null;
  location: string | null;
  is_active: boolean;
  external_key: string | null;
  created_by: string | null;
}

/**
 * Events overlapping a given month. Returns [] if the backend is unavailable.
 * revalidate: ISR window in seconds. The /events page (force-dynamic) passes 0 for
 * fresh data; the home page passes a window so it stays ISR (a no-store fetch would
 * make the whole home route dynamic + uncached).
 */
export async function getEventsForMonth(
  year: number,
  month: number,
  revalidate = 0,
): Promise<EventItem[]> {
  const backendUrl = getBackendUrlOptional();
  if (!backendUrl) return [];

  try {
    const res = await fetch(`${backendUrl}/api/v1/events?year=${year}&month=${month}`, {
      next: { revalidate },
      signal: AbortSignal.timeout(10000),
    });
    if (!res.ok) return [];
    const data = await res.json();
    return data?.events ?? [];
  } catch {
    return [];
  }
}

export interface GroupReadProgress {
  participant_count: number;
  completed_count: number;
  total_duration_seconds: number;
  total_characters: number;
  total_logs: number;
}

export interface GroupReadItem {
  id: number;
  event_type: 'group_read';
  vndb_id: string | null;
  url: string | null;
  title: string;
  title_jp: string | null;
  title_romaji: string | null;
  image_url: string | null;
  cover_url?: string | null;
  image_sexual?: number | null;
  start_at: string | null;
  end_at: string | null;
  duration_days: number | null;
  estimated_hours: number | null;
  cycle_number: number | null;
  status: 'active' | 'upcoming' | 'completed';
  source: 'muramasa' | 'hikaru';
  progress: GroupReadProgress | null;
}

export interface GroupReadCardData extends GroupReadItem {
  vn: VNDetail;
}

export interface FrontPageGroupReads {
  active: GroupReadCardData[];
  recent: GroupReadCardData[];
  nowMs: number;
}

/**
 * Active and most recent completed group reads for the front page, resolved
 * to full VN data (score, developers, tags). Keeps the home route ISR via
 * `revalidate`.
 */
export async function getFrontPageGroupReads(revalidate = 300): Promise<FrontPageGroupReads> {
  const nowMs = Date.now();
  const backendUrl = getBackendUrlOptional();
  if (!backendUrl) return { active: [], recent: [], nowMs };

  let data: { active?: GroupReadItem[]; recent?: GroupReadItem[] } | null = null;
  try {
    const res = await fetch(`${backendUrl}/api/v1/events/group-reads`, {
      next: { revalidate },
      signal: AbortSignal.timeout(10000),
    });
    if (!res.ok) return { active: [], recent: [], nowMs };
    data = await res.json();
  } catch {
    return { active: [], recent: [], nowMs };
  }

  const rawActive = data?.active ?? [];
  const rawRecent = data?.recent ?? [];

  const resolveItem = async (item: GroupReadItem): Promise<GroupReadCardData | null> => {
    const idFromUrl = item.url?.match(/\/vn\/(\d+)/)?.[1];
    const idFromField = item.vndb_id?.replace(/\D/g, '');
    const numericId = idFromUrl || idFromField;
    if (!numericId) return null;
    const vn = await getVNForMetadata(numericId);
    if (!vn) return null;
    return { ...item, vn };
  };

  if (rawActive.length > 0) {
    const resolved = await Promise.all(rawActive.map(resolveItem));
    return {
      active: resolved.filter((x): x is GroupReadCardData => x !== null),
      recent: [],
      nowMs,
    };
  }

  if (rawRecent.length > 0) {
    const first = await resolveItem(rawRecent[0]);
    return {
      active: [],
      recent: first ? [first] : [],
      nowMs,
    };
  }

  return { active: [], recent: [], nowMs };
}

export interface ClubPickHistory {
  events: EventItem[];
  total: number; // matching rows in the archive, not just the page returned
}

/**
 * Past club picks, newest first. Returns an empty archive if the backend is
 * unavailable, so the page renders its explanation rather than an error.
 *
 * revalidate: the archive only changes when a pick is announced, so it is cached
 * for an hour rather than fetched per request.
 */
export async function getClubPickHistory(
  limit = 120,
  offset = 0,
  revalidate = 3600,
): Promise<ClubPickHistory> {
  const backendUrl = getBackendUrlOptional();
  if (!backendUrl) return { events: [], total: 0 };

  try {
    const res = await fetch(
      `${backendUrl}/api/v1/events/history?limit=${limit}&offset=${offset}`,
      { next: { revalidate }, signal: AbortSignal.timeout(10000) },
    );
    if (!res.ok) return { events: [], total: 0 };
    const data = await res.json();
    return { events: data?.events ?? [], total: data?.total ?? 0 };
  } catch {
    return { events: [], total: 0 };
  }
}

/**
 * Soonest upcoming events. Returns [] if the backend is unavailable.
 *
 * Fetched fresh by default, which is right for the calendar page. A page that is otherwise
 * served from the ISR cache passes a window instead, so this one call does not make the
 * whole route dynamic.
 */
export async function getUpcomingEvents(limit = 20, revalidate?: number): Promise<EventItem[]> {
  const backendUrl = getBackendUrlOptional();
  if (!backendUrl) return [];

  try {
    const res = await fetch(`${backendUrl}/api/v1/events/upcoming?limit=${limit}`, {
      ...(revalidate ? { next: { revalidate } } : { cache: 'no-store' }),
      signal: AbortSignal.timeout(10000),
    });
    if (!res.ok) return [];
    return res.json();
  } catch {
    return [];
  }
}
