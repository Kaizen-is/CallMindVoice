/**
 * A voice's gender as a small coloured word (female red, male blue, neutral grey): the same on
 * Models ▸ Voices and Models ▸ STS. The TTS voices carry it as a leading ♀/♂ in their note
 * (backend/app/custom_voices.py `_gendered`); `splitGender` turns that into a gender and the rest.
 */
import type { Translate } from '@/lib/i18n';
import { Badge } from '@/components/ui/primitives';

export type Gender = 'female' | 'male' | 'neutral';

const TONE = { female: 'brand', male: 'info', neutral: 'neutral' } as const;
const FALLBACK = { female: 'Female', male: 'Male', neutral: 'Neutral' } as const;

export function GenderBadge({ gender, t, className }: { gender: Gender; t: Translate; className?: string }) {
  return (
    <Badge tone={TONE[gender]} className={className}>
      {t(`sts.${gender}`, FALLBACK[gender])}
    </Badge>
  );
}

/** "♀ Calm & meditative" → female, "Calm & meditative"; a note without the sign has no gender. */
export function splitGender(note: string): { gender: Gender | null; rest: string } {
  if (note.startsWith('♀')) return { gender: 'female', rest: note.slice(1).trim() };
  if (note.startsWith('♂')) return { gender: 'male', rest: note.slice(1).trim() };
  return { gender: null, rest: note };
}
