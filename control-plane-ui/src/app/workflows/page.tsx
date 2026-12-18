'use client';

import { useEffect, useState } from 'react';
import { type Agent, apiFetch } from '@/lib/api';
import { WorkflowsListSection } from '@/components/workflows-list-section';

export default function AgentsPage() {
  const [agents, setAgents] = useState<Agent[]>([]);
  const [loading, setLoading] = useState(true);
  const [togglingAgent, setTogglingAgent] = useState<string | null>(null);

  useEffect(() => {
    loadAgents();
  }, []);

  async function loadAgents() {
    setLoading(true);
    try {
      const data = await apiFetch<Agent[]>('/api/agents');
      setAgents(data);
    } catch (e) {
      console.error('Failed to load agents:', e);
    }
    setLoading(false);
  }

  async function toggleAgentPaused(agent: Agent) {
    setTogglingAgent(agent.id);
    try {
      const updated = await apiFetch<Agent>(
        `/api/agents/${agent.name}/${agent.paused ? 'resume' : 'pause'}`,
        { method: 'POST' },
      );
      setAgents((current) =>
        current.map((entry) => (entry.id === updated.id ? updated : entry)),
      );
    } catch (e) {
      console.error(`Failed to ${agent.paused ? 'resume' : 'pause'} agent:`, e);
    } finally {
      setTogglingAgent(null);
    }
  }

  const totalSchedules = agents.reduce((sum, agent) => {
    const config = agent.config as Record<string, unknown>;
    return (
      sum + ((config.schedules as Array<unknown> | undefined) || []).length
    );
  }, 0);
  const activeCount = agents.filter((a) => !a.paused).length;

  return (
    <div className="space-y-10">
      <section className="space-y-4 pt-4">
        <div className="flex flex-col gap-6 xl:flex-row xl:items-end xl:justify-between">
          <div className="max-w-2xl space-y-4">
            <h1 className="font-display text-4xl font-normal leading-[1.15] tracking-tight text-[var(--color-text-primary)]">
              Workflows
            </h1>
          </div>
        </div>
        <div className="mt-6 grid gap-3 sm:grid-cols-3">
          <StatCard label="Total" value={agents.length} />
          <StatCard label="Active" value={activeCount} />
          <StatCard label="Schedules" value={totalSchedules} />
        </div>
      </section>
      <WorkflowsListSection
        agents={agents}
        loading={loading}
        togglingAgent={togglingAgent}
        onToggleAgentPaused={toggleAgentPaused}
      />
    </div>
  );
}

function StatCard({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="rounded-card border border-ops-border bg-ops-surface px-4 py-4">
      <div className="text-[10px] uppercase tracking-[0.18em] text-[var(--color-text-tertiary)]">
        {label}
      </div>
      <div className="mt-2 text-2xl font-medium text-[var(--color-text-primary)]">
        {value}
      </div>
    </div>
  );
}
