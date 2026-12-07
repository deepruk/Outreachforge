import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowUpRight, Check, CircleHelp, Linkedin, Plus, RefreshCw, Send } from "lucide-react";
import AppShell, { PageHeader } from "@/components/AppShell";
import { apiGet, apiPatch, apiPost } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { toast } from "sonner";

type Account = { id: string; name: string; profile_url: string; display_name: string; status: string };
type Lead = { id: string; name?: string; email?: string; company_name?: string; title?: string; linkedin_profile_url?: string };
type Campaign = { id: string; name: string; status: string; steps: { type: string; message: string; delay_days: number }[] };
type Task = { id: string; campaign_id: string; crm_lead_id: string; linkedin_account_id: string; type: string; label: string; message_draft: string; status: string; due_at: string };
type Dashboard = { accounts: number; active_campaigns: number; enrollments: number; pending_tasks: number; completed_tasks: number; activities: number };

const panel = "rounded-xl border border-border bg-card p-4";
const field = "h-10 w-full rounded-md border border-input bg-background px-3 text-sm outline-none focus:ring-2 focus:ring-ring";

export default function LinkedInOutreach() {
  const qc = useQueryClient();
  const [tab, setTab] = useState<"overview" | "accounts" | "campaigns" | "tasks">("overview");
  const [accountName, setAccountName] = useState("");
  const [accountUrl, setAccountUrl] = useState("");
  const [campaignName, setCampaignName] = useState("");
  const [accountId, setAccountId] = useState("");
  const [stepMessage, setStepMessage] = useState("Hi {{first_name}}, I came across your work at {{company}} and thought it would be great to connect.");
  const [selected, setSelected] = useState<string[]>([]);
  const [query, setQuery] = useState("");
  const dashboard = useQuery({ queryKey: ["linkedin-dashboard"], queryFn: () => apiGet<Dashboard>("/linkedin/dashboard") });
  const accounts = useQuery({ queryKey: ["linkedin-accounts"], queryFn: () => apiGet<Account[]>("/linkedin/accounts") });
  const leads = useQuery({ queryKey: ["linkedin-leads"], queryFn: () => apiGet<Lead[]>("/linkedin/leads") });
  const campaigns = useQuery({ queryKey: ["linkedin-campaigns"], queryFn: () => apiGet<Campaign[]>("/linkedin/campaigns") });
  const tasks = useQuery({ queryKey: ["linkedin-tasks"], queryFn: () => apiGet<Task[]>("/linkedin/tasks") });
  const filteredLeads = useMemo(() => (leads.data ?? []).filter((l) => [l.name, l.company_name, l.title, l.email].join(" ").toLowerCase().includes(query.toLowerCase())), [leads.data, query]);
  const refresh = () => qc.invalidateQueries({ queryKey: ["linkedin"] });
  const addAccount = useMutation({
    mutationFn: () => apiPost<Account>("/linkedin/accounts", { name: accountName, profile_url: accountUrl, display_name: accountName }),
    onSuccess: () => { setAccountName(""); setAccountUrl(""); refresh(); toast.success("LinkedIn account added"); },
    onError: () => toast.error("Could not add account"),
  });
  const createCampaign = useMutation({
    mutationFn: async () => {
      if (!accountId) throw new Error("Choose a LinkedIn account");
      if (!selected.length) throw new Error("Select at least one CRM lead");
      const campaign = await apiPost<Campaign>("/linkedin/campaigns", {
        name: campaignName, account_ids: [accountId], stop_on_reply: true,
        steps: [{ type: "connection_request", message: stepMessage, delay_days: 0, label: "Prepare connection request" },
          { type: "wait_for_connection", message: "", delay_days: 0, label: "Check connection status" },
          { type: "send_message", message: "Thanks for connecting, {{first_name}}. I wanted to share a quick idea that may be relevant to {{company}}.", delay_days: 2, label: "Prepare follow-up message" },
          { type: "end", message: "", delay_days: 0, label: "Finish" }],
      });
      await apiPost("/linkedin/campaigns/" + campaign.id + "/launch", selected);
      return campaign;
    },
    onSuccess: () => { setCampaignName(""); setSelected([]); refresh(); toast.success("Campaign launched. Tasks are ready for your review."); setTab("tasks"); },
    onError: (e: Error) => toast.error(e.message || "Could not create campaign"),
  });
  const completeTask = useMutation({
    mutationFn: ({ id, outcome }: { id: string; outcome: string }) => apiPost("/linkedin/tasks/" + id + "/complete", { outcome }),
    onSuccess: () => { refresh(); toast.success("Activity recorded"); },
    onError: () => toast.error("Could not update task"),
  });
  const pauseCampaign = useMutation({
    mutationFn: (id: string) => apiPost("/linkedin/campaigns/" + id + "/pause", {}),
    onSuccess: () => { refresh(); toast.success("Campaign paused"); },
  });
  const resumeCampaign = useMutation({
    mutationFn: (id: string) => apiPost("/linkedin/campaigns/" + id + "/resume", {}),
    onSuccess: () => { refresh(); toast.success("Campaign resumed"); },
  });
  const toggleLead = (id: string) => setSelected((old) => old.includes(id) ? old.filter((x) => x !== id) : [...old, id]);
  const pendingTasks = (tasks.data ?? []).filter((t) => ["ready", "queued", "in_progress"].includes(t.status));

  return <AppShell wide>
    <PageHeader title="LinkedIn Outreach" eyebrow="OUTREACH" subtitle="Plan prospecting workflows, prepare messages, and record actions you complete on LinkedIn." actions={<Button variant="outline" size="sm" onClick={() => { dashboard.refetch(); accounts.refetch(); leads.refetch(); campaigns.refetch(); tasks.refetch(); }}><RefreshCw className="mr-2 size-4" />Refresh</Button>} />
    <div className="mb-6 flex flex-wrap gap-2">
      {(["overview", "accounts", "campaigns", "tasks"] as const).map((t) => <Button key={t} size="sm" variant={tab === t ? "default" : "outline"} onClick={() => setTab(t)} className="capitalize">{t}</Button>)}
    </div>
    {tab === "overview" && <>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
        {[["Accounts", dashboard.data?.accounts ?? 0], ["Active campaigns", dashboard.data?.active_campaigns ?? 0], ["Enrolled prospects", dashboard.data?.enrollments ?? 0], ["Pending tasks", dashboard.data?.pending_tasks ?? 0], ["Completed tasks", dashboard.data?.completed_tasks ?? 0]].map(([label, value]) => <div className={panel} key={label}><p className="text-sm text-muted-foreground">{label}</p><p className="mt-2 text-2xl font-semibold">{value}</p></div>)}
      </div>
      <div className="mt-5 grid gap-4 lg:grid-cols-2">
        <section className={panel}><div className="flex items-center gap-2"><Linkedin className="size-5 text-sky-500" /><h2 className="font-semibold">Manual-first workflow</h2></div><p className="mt-2 text-sm text-muted-foreground">OutreachForge prepares your next action and message. Open the LinkedIn profile, complete the action yourself, then record the outcome here. Nothing is sent automatically.</p><div className="mt-4 flex flex-wrap gap-2"><Button onClick={() => setTab("accounts")}>Add account</Button><Button variant="outline" onClick={() => setTab("campaigns")}>Create campaign</Button></div></section>
        <section className={panel}><h2 className="font-semibold">Next actions</h2><p className="mt-1 text-sm text-muted-foreground">{pendingTasks.length} task(s) waiting for review</p><div className="mt-3 space-y-2">{pendingTasks.slice(0, 4).map((t) => <div key={t.id} className="flex items-center justify-between gap-3 rounded-lg bg-muted/40 p-3"><div className="min-w-0"><p className="truncate text-sm font-medium">{t.label}</p><p className="text-xs text-muted-foreground">{new Date(t.due_at).toLocaleDateString()}</p></div><Button size="sm" variant="outline" onClick={() => setTab("tasks")}>Open</Button></div>)}{pendingTasks.length === 0 && <p className="py-4 text-sm text-muted-foreground">No pending tasks. Add an account and launch a campaign to get started.</p>}</div></section>
      </div>
    </>}
    {tab === "accounts" && <div className="grid gap-4 lg:grid-cols-[360px_1fr]">
      <section className={panel}><h2 className="font-semibold">Add LinkedIn account</h2><p className="mb-4 mt-1 text-sm text-muted-foreground">Register the profile you will use to perform outreach manually.</p><a href="/api/linkedin/oauth/start" className="mb-4 flex h-10 w-full items-center justify-center rounded-md bg-[#0A66C2] px-4 text-sm font-medium text-white hover:bg-[#004182]">Connect with LinkedIn</a><p className="mb-3 text-xs text-muted-foreground">Authorize your LinkedIn profile securely. This connects your identity only; outreach actions remain manual.</p><label className="mb-1 block text-xs font-medium">Account name</label><Input value={accountName} onChange={(e) => setAccountName(e.target.value)} placeholder="e.g. Deepanshu - Rohence" /><label className="mb-1 mt-3 block text-xs font-medium">LinkedIn profile URL</label><Input value={accountUrl} onChange={(e) => setAccountUrl(e.target.value)} placeholder="https://www.linkedin.com/in/..." /><Button className="mt-4 w-full" disabled={!accountName.trim() || !accountUrl.trim() || addAccount.isPending} onClick={() => addAccount.mutate()}><Plus className="mr-2 size-4" />Add account</Button></section>
      <section className={panel}><h2 className="font-semibold">Your accounts</h2><div className="mt-3 space-y-2">{(accounts.data ?? []).map((a) => <div key={a.id} className="flex items-center justify-between gap-3 rounded-lg border border-border p-3"><div className="min-w-0"><p className="font-medium">{a.name}</p><a className="block truncate text-xs text-sky-500 hover:underline" href={a.profile_url} target="_blank" rel="noreferrer">{a.profile_url}</a></div><span className="rounded-full bg-muted px-2 py-1 text-xs capitalize">{a.status}</span></div>)}{!accounts.data?.length && <p className="py-8 text-center text-sm text-muted-foreground">No LinkedIn accounts added yet.</p>}</div></section>
    </div>}
    {tab === "campaigns" && <div className="grid gap-4 xl:grid-cols-[390px_1fr]">
      <section className={panel}><h2 className="font-semibold">Create a campaign</h2><p className="mb-4 mt-1 text-sm text-muted-foreground">A simple connection request followed by a message after acceptance.</p><label className="mb-1 block text-xs font-medium">Campaign name</label><Input value={campaignName} onChange={(e) => setCampaignName(e.target.value)} placeholder="Marketing agency outreach" /><label className="mb-1 mt-3 block text-xs font-medium">LinkedIn account</label><select className={field} value={accountId} onChange={(e) => setAccountId(e.target.value)}><option value="">Select account</option>{(accounts.data ?? []).map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}</select><label className="mb-1 mt-3 block text-xs font-medium">Connection note template</label><Textarea value={stepMessage} onChange={(e) => setStepMessage(e.target.value)} rows={4} /><p className="mt-2 text-xs text-muted-foreground">Variables supported in drafts: {"{{first_name}}"}, {"{{company}}"}.</p><Button className="mt-4 w-full" disabled={!campaignName.trim() || !accountId || !selected.length || createCampaign.isPending} onClick={() => createCampaign.mutate()}><Send className="mr-2 size-4" />Launch for {selected.length} selected</Button></section>
      <section className={panel}><div className="flex flex-wrap items-center justify-between gap-3"><div><h2 className="font-semibold">Choose CRM prospects</h2><p className="text-sm text-muted-foreground">Prospects are pulled from your existing CRM; no duplicate lead records are created.</p></div><span className="text-xs text-muted-foreground">{selected.length} selected</span></div><Input className="mt-3" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search name, company, title..." /><div className="mt-3 max-h-[520px] space-y-1 overflow-auto">{filteredLeads.map((l) => <label key={l.id} className="flex cursor-pointer items-center gap-3 rounded-lg p-3 hover:bg-muted/50"><input type="checkbox" checked={selected.includes(l.id)} onChange={() => toggleLead(l.id)} /><div className="min-w-0 flex-1"><p className="truncate text-sm font-medium">{l.name || l.email || "Unnamed prospect"}</p><p className="truncate text-xs text-muted-foreground">{[l.title, l.company_name].filter(Boolean).join(" · ")}</p></div>{l.linkedin_profile_url ? <a href={l.linkedin_profile_url} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()} className="text-xs text-sky-500">Profile <ArrowUpRight className="inline size-3" /></a> : <button type="button" onClick={(e) => { e.preventDefault(); const url = window.prompt("LinkedIn profile URL for " + (l.name || "this prospect")); if (url) apiPatch("/linkedin/leads/" + l.id, { linkedin_profile_url: url }).then(() => qc.invalidateQueries({ queryKey: ["linkedin-leads"] })).catch(() => toast.error("Could not save profile URL")); }} className="text-xs text-muted-foreground hover:text-foreground">Add profile</button>}</label>)}{!filteredLeads.length && <p className="py-8 text-center text-sm text-muted-foreground">No CRM leads found. Add prospects in CRM first.</p>}</div></section>
      <section className={panel + " xl:col-span-2"}><h2 className="font-semibold">Existing campaigns</h2><div className="mt-3 grid gap-2 md:grid-cols-2">{(campaigns.data ?? []).map((c) => <div key={c.id} className="flex items-center justify-between gap-3 rounded-lg border border-border p-3"><div><p className="font-medium">{c.name}</p><p className="text-xs capitalize text-muted-foreground">{c.status} · {c.steps.length} steps</p></div>{c.status === "active" && <Button size="sm" variant="outline" onClick={() => pauseCampaign.mutate(c.id)}>Pause</Button>}{c.status === "paused" && <Button size="sm" variant="outline" onClick={() => resumeCampaign.mutate(c.id)}>Resume</Button>}</div>)}{!campaigns.data?.length && <p className="text-sm text-muted-foreground">No campaigns yet.</p>}</div></section>
    </div>}
    {tab === "tasks" && <section className={panel}><div className="flex items-center justify-between gap-3"><div><h2 className="font-semibold">LinkedIn task queue</h2><p className="text-sm text-muted-foreground">Complete the action in LinkedIn first, then record what happened.</p></div><span className="text-xs text-muted-foreground">{pendingTasks.length} pending</span></div><div className="mt-4 space-y-3">{pendingTasks.map((t) => { const lead = leads.data?.find((l) => l.id === t.crm_lead_id); const account = accounts.data?.find((a) => a.id === t.linkedin_account_id); return <div key={t.id} className="rounded-lg border border-border p-4"><div className="flex flex-wrap items-start justify-between gap-3"><div><p className="font-semibold">{lead?.name || lead?.email || "CRM prospect"}</p><p className="text-xs text-muted-foreground">{[lead?.title, lead?.company_name, account?.name].filter(Boolean).join(" · ")}</p><p className="mt-2 text-sm font-medium">{t.label}</p></div><span className="rounded-full bg-muted px-2 py-1 text-xs">{new Date(t.due_at).toLocaleString()}</span></div>{t.message_draft && <div className="mt-3 whitespace-pre-wrap rounded-md bg-muted/40 p-3 text-sm">{t.message_draft}</div>}<div className="mt-3 flex flex-wrap gap-2">{lead?.linkedin_profile_url && <Button size="sm" variant="outline" onClick={() => window.open(lead.linkedin_profile_url, "_blank", "noopener,noreferrer")}>Open profile <ArrowUpRight className="ml-1 size-3.5" /></Button>}{t.type === "wait_for_connection" ? <><Button size="sm" onClick={() => completeTask.mutate({ id: t.id, outcome: "connection_accepted" })}><Check className="mr-1 size-4" />Accepted</Button><Button size="sm" variant="outline" disabled={new Date(t.due_at) > new Date()} onClick={() => completeTask.mutate({ id: t.id, outcome: "still_pending" })}>Still pending</Button><Button size="sm" variant="outline" onClick={() => completeTask.mutate({ id: t.id, outcome: "connection_declined" })}>Declined</Button></> : <Button size="sm" disabled={new Date(t.due_at) > new Date()} onClick={() => completeTask.mutate({ id: t.id, outcome: t.type === "connection_request" ? "connection_request_sent" : "message_sent" })}><Check className="mr-1 size-4" />Mark sent</Button>}<Button size="sm" variant="outline" onClick={() => completeTask.mutate({ id: t.id, outcome: "skipped" })}>Skip</Button></div></div>; })}{pendingTasks.length === 0 && <p className="py-10 text-center text-sm text-muted-foreground">Your task queue is clear.</p>}</div></section>}
    <div className="mt-5 flex items-start gap-2 rounded-lg border border-amber-500/20 bg-amber-500/5 p-3 text-xs text-muted-foreground"><CircleHelp className="mt-0.5 size-4 shrink-0" /><p>LinkedIn execution is manual. Mark a task as sent only after you have completed it in LinkedIn. This workspace does not automate LinkedIn logins, scraping, connection requests, or messages.</p></div>
  </AppShell>;
}
