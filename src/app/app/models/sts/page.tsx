import type { Metadata } from 'next';
import type { ComponentProps } from 'react';
import { requireSession } from '@/lib/auth';
import { coreGet } from '@/lib/core';
import { StsModels } from './sts';

export const metadata: Metadata = { title: 'STS models' };
export const dynamic = 'force-dynamic';

/** Speech-to-speech models and their voices, from the Python backend (`GET /views/models/sts`). */
type StsData = Omit<ComponentProps<typeof StsModels>, 'locale'>;

export default async function StsModelsPage() {
  const { user } = await requireSession();
  const data = await coreGet<StsData>('/views/models/sts');

  return (
    <StsModels
      locale={user.locale}
      available={data.available}
      isolation={data.isolation}
      models={data.models}
      voices={data.voices}
      tool={data.tool}
      tools={data.tools}
    />
  );
}
