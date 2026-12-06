import { useMemo, useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Building2, BriefcaseBusiness, CheckSquare, Plus, Search, Users, ChartNoAxesCombined, Upload, Trash2, List, LayoutGrid, Filter } from "lucide-react";
import { apiDelete, apiGet, apiPatch, apiPost, apiPut } from "@/lib/api";
import AppShell, { PageHeader } from "@/components/AppShell";
import EmailVerificationPanel from "@/components/EmailVerificationPanel";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Panel, StatCard } from "@/components/ui-kit";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";

type Tab = "leads" | "deals" | "contacts" | "companies" | "tasks" | "notes";
type Stage = { id: string; name: string; position: number; kind: "open" | "won" | "lost" };
type RecordRow = { id: string; name?: string; title?: string; email?: string; email_validation_status?: string; company_name?: string; stage_id?: string; stage_name?: string; value?: number; status?: string; source?: string; created_at?: string; due_at?: string; body?: string; description?: string };
type Metrics = { contacts: number; companies: number; leads: number; open_deals: number; pipeline_value: number; won_value: number; open_tasks: number; overdue_tasks: number };
type CRMConfig = { auto_create_contacts_from_replies: boolean; auto_log_email_activity: boolean; auto_create_tasks_for_positive_replies: boolean };
type ActivityRow = { id: string; entity_type: string; action: string; details: Record<string, unknown>; created_at: string };

function parseCsv(text: string): string[][] {
  const rows: string[][] = [];
  let row: string[] = [], cell = "", quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === '"') { if (quoted && text[i + 1] === '"') { cell += '"'; i++; } else quoted = !quoted; }
    else if (ch === "," && !quoted) { row.push(cell.trim()); cell = ""; }
    else if ((ch === "\n" || ch === "\r") && !quoted) { if (ch === "\r" && text[i + 1] === "\n") i++; row.push(cell.trim()); cell = ""; if (row.some(Boolean)) rows.push(row); row = []; }
    else cell += ch;
  }
  row.push(cell.trim()); if (row.some(Boolean)) rows.push(row);
  return rows;
}

const tabs: { id: Tab; label: string; icon: typeof Users }[] = [
  { id: "leads", label: "Lead pipeline", icon: Users },
  { id: "deals", label: "Sales pipeline", icon: BriefcaseBusiness },
  { id: "contacts", label: "Contacts", icon: Users },
  { id: "companies", label: "Companies", icon: Building2 },
  { id: "tasks", label: "Tasks", icon: CheckSquare },
  { id: "notes", label: "Notes", icon: ChartNoAxesCombined },
];

export default function CRM() {
  const [tab, setTab] = useState<Tab>("leads");
  const [q, setQ] = useState("");
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [company, setCompany] = useState("");
  const [extra, setExtra] = useState("");
  const [value, setValue] = useState("0");
  const [stageId, setStageId] = useState("new");
  const [importFeedback, setImportFeedback] = useState<string | null>(null);
  const [leadView, setLeadView] = useState<"list" | "board">("list");
  const [stageFilter, setStageFilter] = useState("all");
  const [sourceFilter, setSourceFilter] = useState("all");
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [jobTitle, setJobTitle] = useState("");
  const fileInput = useRef<HTMLInputElement>(null);
  const qc = useQueryClient();
  const metrics = useQuery({ queryKey: ["crm", "dashboard"], queryFn: () => apiGet<Metrics>("/crm/dashboard") });
  const settings = useQuery({ queryKey: ["crm", "settings"], queryFn: () => apiGet<CRMConfig>("/crm/settings") });
  const activityLog = useQuery({ queryKey: ["crm", "activity"], queryFn: () => apiGet<ActivityRow[]>("/crm/activity/recent?limit=20") });
  const saveSettings = useMutation({
    mutationFn: (next: CRMConfig) => apiPut<CRMConfig>("/crm/settings", next),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["crm", "settings"] }),
  });
  const pipeline = tab === "leads" || tab === "deals" ? tab : null;
  const stages = useQuery({ queryKey: ["crm", "pipeline", pipeline], queryFn: () => apiGet<Stage[]>(`/crm/pipelines/${pipeline}`), enabled: !!pipeline });
  const rows = useQuery({ queryKey: ["crm", tab, q], queryFn: () => apiGet<RecordRow[]>(`/crm/${tab}?q=${encodeURIComponent(q)}`) });
  const refresh = () => { qc.invalidateQueries({ queryKey: ["crm"] }); setSelectedIds([]); };
  const visibleLeads = useMemo(() => (rows.data ?? []).filter((r) => (stageFilter === "all" || r.stage_id === stageFilter) && (sourceFilter === "all" || (r.source || "manual") === sourceFilter)), [rows.data, stageFilter, sourceFilter]);
  const bulkMove = useMutation({ mutationFn: async (nextStage: string) => Promise.all(selectedIds.map((id) => apiPatch<RecordRow>("/crm/leads/" + id, { stage_id: nextStage }))), onSuccess: refresh });
  const bulkDelete = useMutation({ mutationFn: async () => Promise.all(selectedIds.map((id) => apiDelete<void>("/crm/leads/" + id))), onSuccess: refresh });
  async function importCsv(file?: File) {
    if (!file) return;
    try {
      const raw = parseCsv(await file.text());
      if (raw.length < 2) { setImportFeedback("The CSV appears to be empty."); return; }
      const headers = raw[0].map((h) => h.toLowerCase().replace(/[^a-z0-9]/g, ""));
      const index = (...keys: string[]) => headers.findIndex((h) => keys.includes(h));
      const ni=index("name","fullname","contactname"), fi=index("firstname","first"), li=index("lastname","last");
      const ei=index("email","emailaddress","workemail"), ci=index("company","companyname","account");
      const ti=index("title","jobtitle","role","position"), si=index("source","leadsource");
      if (ei < 0) { setImportFeedback("CSV import needs an Email column. Use Name, Email, Company, Job Title and Source headers."); return; }
      const existing = new Set((rows.data ?? []).map((r) => (r.email || "").toLowerCase()).filter(Boolean));
      const get=(line:string[],i:number)=>i>=0?(line[i]||"").trim():"";
      let imported=0, skipped=0, failed=0;
      for (const line of raw.slice(1)) {
        const emailValue=get(line,ei).toLowerCase();
        if (!emailValue || existing.has(emailValue)) { skipped++; continue; }
        const fullName=get(line,ni)||[get(line,fi),get(line,li)].filter(Boolean).join(" ")||emailValue;
        try { await apiPost<RecordRow>("/crm/leads",{name:fullName,email:emailValue,company_name:get(line,ci),title:get(line,ti),source:get(line,si)||"csv_import"}); existing.add(emailValue); imported++; }
        catch { failed++; }
      }
      setImportFeedback("CSV import complete: "+imported+" added, "+skipped+" skipped (blank or duplicate email), "+failed+" failed.");
      refresh();
    } catch (error) { setImportFeedback(error instanceof Error ? "CSV import failed: "+error.message : "CSV import failed."); }
    finally { if(fileInput.current) fileInput.current.value=""; }
  }
  const create = useMutation({
    mutationFn: (data: Record<string, unknown>) => apiPost<RecordRow>(`/crm/${tab}`, data),
    onSuccess: () => { setName(""); setEmail(""); setCompany(""); setExtra(""); setValue("0"); setJobTitle(""); refresh(); },
  });
  const importLeads = useMutation({
    mutationFn: () => apiPost<{ imported: number }>("/crm/import-outreach-leads"),
    onMutate: () => setImportFeedback(null),
    onSuccess: (result) => {
      setImportFeedback(result.imported
        ? "Imported " + result.imported + " outreach lead(s) into the Lead pipeline."
        : "No new leads to import. Your existing outreach leads may already be in the CRM.");
      refresh();
      qc.invalidateQueries({ queryKey: ["crm", "dashboard"] });
    },
    onError: (error) => setImportFeedback(error instanceof Error ? "Import failed: " + error.message : "Import failed. Please try again."),
  });
  const move = useMutation({
    mutationFn: ({ id, next }: { id: string; next: string }) => apiPatch<RecordRow>(`/crm/${tab}/${id}`, { stage_id: next }),
    onSuccess: refresh,
  });
  const grouped = useMemo(() => {
    const out = new Map<string, RecordRow[]>();
    for (const s of stages.data ?? []) out.set(s.id, []);
    for (const row of rows.data ?? []) out.get(row.stage_id || stages.data?.[0]?.id || "")?.push(row);
    return out;
  }, [rows.data, stages.data]);

  function submit(e: FormEvent) {
    e.preventDefault();
    const data: Record<string, unknown> =
      tab === "contacts" ? { name: name.trim(), email: email.trim(), company_name: company.trim(), title: extra.trim() } :
      tab === "companies" ? { name: name.trim(), domain: email.trim(), industry: extra.trim() } :
      tab === "leads" ? { name: name.trim(), email: email.trim(), company_name: company.trim(), title: jobTitle.trim(), source: extra.trim() || "manual", stage_id: stageId } :
      tab === "deals" ? { name: name.trim(), company_name: company.trim(), value: Number(value) || 0, contact_email: email.trim(), stage_id: stageId } :
      tab === "tasks" ? { title: name.trim(), description: company.trim(), contact_email: email.trim(), due_at: extra ? new Date(extra).toISOString() : null } :
      { body: name.trim(), entity_type: "general" };
    create.mutate(data);
  }

  const k = metrics.data;
  return <AppShell>
    <PageHeader eyebrow="Relationships & revenue" title="CRM" subtitle="Manage leads, accounts, opportunities and follow-ups without changing your outreach campaigns." actions={<>
      {tab === "leads" && <><input ref={fileInput} type="file" accept=".csv,text/csv" className="hidden" onChange={(e) => importCsv(e.target.files?.[0])} /><Button size="sm" variant="outline" onClick={() => fileInput.current?.click()}><Upload className="mr-1 size-4" />Import CSV</Button><Button size="sm" variant="outline" onClick={() => importLeads.mutate()} disabled={importLeads.isPending}>{importLeads.isPending ? "Importing…" : "Import outreach leads"}</Button></>}
      <Button size="sm" onClick={() => document.getElementById("crm-create-form")?.scrollIntoView({ behavior: "smooth" })}><Plus className="mr-1 size-4" />{tab === "leads" ? "Add lead" : "Add record"}</Button>
    </>} />
    {importFeedback && <div role="status" className="mb-4 rounded-md border border-border bg-muted/30 px-4 py-3 text-sm">{importFeedback}</div>}
    <div className="mb-5 grid grid-cols-2 gap-3 md:grid-cols-4">
      <StatCard testId="crm-contacts" label="Contacts" value={String(k?.contacts ?? "—")} icon={Users} />
      <StatCard testId="crm-leads" label="Leads" value={String(k?.leads ?? "—")} icon={Users} />
      <StatCard testId="crm-pipeline" label="Open opportunities" value={String(k?.open_deals ?? "—")} icon={BriefcaseBusiness} />
      <StatCard testId="crm-overdue" label="Overdue tasks" value={String(k?.overdue_tasks ?? "—")} icon={CheckSquare} />
    </div>
    <Panel title="CRM workspace" testId="crm-workspace">
      <div className="flex flex-wrap gap-1 border-b border-border p-3">
        {tabs.map((t) => <Button key={t.id} size="sm" variant={tab === t.id ? "default" : "ghost"} onClick={() => setTab(t.id)}><t.icon className="mr-1 size-3.5" />{t.label}</Button>)}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3 p-3">
        <div className="relative w-full max-w-sm"><Search className="absolute left-3 top-2.5 size-4 text-muted-foreground" /><Input value={q} onChange={(e) => setQ(e.target.value)} placeholder={`Search ${tab}...`} className="pl-9" /></div>
        <span className="text-xs text-muted-foreground">{rows.data?.length ?? 0} records</span>
      </div>
      <form id="crm-create-form" onSubmit={submit} className="grid gap-2 border-y border-border bg-muted/20 p-3 sm:grid-cols-2 lg:grid-cols-5">
        <Input required value={name} onChange={(e) => setName(e.target.value)} placeholder={tab === "tasks" ? "Task title" : tab === "notes" ? "Write a note" : tab === "deals" ? "Opportunity name" : tab === "leads" ? "Lead name" : tab === "companies" ? "Company name" : "Contact name"} />
        {["contacts", "leads", "deals", "tasks", "companies"].includes(tab) && <Input value={email} onChange={(e) => setEmail(e.target.value)} type={tab === "companies" ? "text" : tab === "tasks" ? "email" : "email"} placeholder={tab === "companies" ? "Domain" : tab === "tasks" ? "Contact email (optional)" : "Email"} />}
        {["contacts", "leads", "deals", "tasks"].includes(tab) && <Input value={company} onChange={(e) => setCompany(e.target.value)} placeholder={tab === "tasks" ? "Description" : "Company"} />}
        {tab === "deals" && <Input value={value} onChange={(e) => setValue(e.target.value)} type="number" min="0" placeholder="Value" />}
        {tab === "companies" && <Input value={extra} onChange={(e) => setExtra(e.target.value)} placeholder="Industry" />}
        {tab === "contacts" && <Input value={extra} onChange={(e) => setExtra(e.target.value)} placeholder="Job title" />}
        {tab === "leads" && <><Input value={jobTitle} onChange={(e) => setJobTitle(e.target.value)} placeholder="Job title" /><Input value={extra} onChange={(e) => setExtra(e.target.value)} placeholder="Source (optional)" /></>}
        {tab === "tasks" && <Input value={extra} onChange={(e) => setExtra(e.target.value)} type="datetime-local" />}
        {(tab === "leads" || tab === "deals") && <select className="h-9 rounded-md border border-input bg-background px-3 text-sm" value={stageId} onChange={(e) => setStageId(e.target.value)}>{(stages.data ?? []).map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}</select>}
        <Button type="submit" size="sm" disabled={create.isPending}><Plus className="mr-1 size-4" />Create</Button>
      </form>
      {rows.isLoading ? <div className="p-8 text-center text-sm text-muted-foreground">Loading CRM records…</div> : <>
        {pipeline === "leads" && <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-3 py-2">
          <div className="flex items-center gap-2 text-xs text-muted-foreground"><Filter className="size-3.5" />Filter leads
            <select aria-label="Filter by stage" className="h-8 rounded-md border border-input bg-background px-2 text-xs" value={stageFilter} onChange={(e) => setStageFilter(e.target.value)}><option value="all">All stages</option>{(stages.data ?? []).map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}</select>
            <select aria-label="Filter by source" className="h-8 rounded-md border border-input bg-background px-2 text-xs" value={sourceFilter} onChange={(e) => setSourceFilter(e.target.value)}><option value="all">All sources</option>{Array.from(new Set((rows.data ?? []).map((r) => r.source || "manual"))).map((s) => <option key={s} value={s}>{s.replaceAll("_", " ")}</option>)}</select>
          </div>
          <div className="flex gap-1"><Button size="sm" variant={leadView === "list" ? "secondary" : "ghost"} onClick={() => setLeadView("list")}><List className="mr-1 size-3.5" />List</Button><Button size="sm" variant={leadView === "board" ? "secondary" : "ghost"} onClick={() => setLeadView("board")}><LayoutGrid className="mr-1 size-3.5" />Board</Button></div>
        </div>}
        {pipeline === "leads" && selectedIds.length > 0 && <div className="flex flex-wrap items-center gap-2 border-b border-border bg-muted/30 px-3 py-2 text-xs">
          <strong>{selectedIds.length} selected</strong>
          <select aria-label="Bulk move selected leads" className="h-8 rounded-md border border-input bg-background px-2" defaultValue="" onChange={(e) => { if (e.target.value) bulkMove.mutate(e.target.value); }}><option value="" disabled>Move to stage…</option>{(stages.data ?? []).map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}</select>
          <Button size="sm" variant="destructive" disabled={bulkDelete.isPending} onClick={() => { if (window.confirm("Delete "+selectedIds.length+" selected leads? This cannot be undone.")) bulkDelete.mutate(); }}><Trash2 className="mr-1 size-3.5" />Delete selected</Button>
          <Button size="sm" variant="ghost" onClick={() => setSelectedIds([])}>Clear</Button>
        </div>}
        {pipeline === "leads" && leadView === "list" ? <Table>
          <TableHeader><TableRow><TableHead><input aria-label="Select all visible leads" type="checkbox" checked={visibleLeads.length>0 && visibleLeads.every((r)=>selectedIds.includes(r.id))} onChange={(e)=>setSelectedIds(e.target.checked?visibleLeads.map((r)=>r.id):[])} /></TableHead><TableHead>Name</TableHead><TableHead>Email</TableHead><TableHead>Email validation</TableHead><TableHead>Company</TableHead><TableHead>Job title</TableHead><TableHead>Stage</TableHead><TableHead>Source</TableHead><TableHead>Added</TableHead></TableRow></TableHeader>
          <TableBody>{visibleLeads.map((r)=><TableRow key={r.id}><TableCell><input aria-label={"Select "+(r.name||r.email)} type="checkbox" checked={selectedIds.includes(r.id)} onChange={(e)=>setSelectedIds((old)=>e.target.checked?[...old,r.id]:old.filter((id)=>id!==r.id))} /></TableCell><TableCell className="font-medium">{r.name||"—"}</TableCell><TableCell>{r.email||"—"}</TableCell><TableCell><span className="text-xs capitalize">{(r.email_validation_status || "not checked").replaceAll("_"," ")}</span></TableCell><TableCell>{r.company_name||"—"}</TableCell><TableCell>{r.title||"—"}</TableCell><TableCell><select aria-label={"Change stage for "+(r.name||r.email)} className="h-8 rounded-md border border-input bg-background px-2 text-xs" value={r.stage_id||""} onChange={(e)=>move.mutate({id:r.id,next:e.target.value})}>{(stages.data??[]).map((s)=><option key={s.id} value={s.id}>{s.name}</option>)}</select></TableCell><TableCell>{(r.source||"manual").replaceAll("_"," ")}</TableCell><TableCell>{r.created_at?new Date(r.created_at).toLocaleDateString():"—"}</TableCell></TableRow>)}</TableBody>
        </Table> : pipeline === "leads" ? <div className="flex gap-3 overflow-x-auto p-3">{(stages.data??[]).map((s)=><section key={s.id} className="w-64 shrink-0 rounded-lg border border-border bg-muted/20 p-3"><div className="mb-3 flex items-center justify-between"><h3 className="text-sm font-semibold">{s.name}</h3><span className="text-xs text-muted-foreground">{visibleLeads.filter((r)=>r.stage_id===s.id).length}</span></div><div className="space-y-2">{visibleLeads.filter((r)=>r.stage_id===s.id).map((r)=><article key={r.id} className="rounded-md border border-border bg-card p-3"><p className="text-sm font-semibold">{r.name}</p><p className="mt-1 text-xs text-muted-foreground">{r.company_name||r.email||"—"}</p><p className="mt-1 text-xs text-muted-foreground">{r.title||""}</p><select aria-label={"Move "+r.name} className="mt-2 h-8 w-full rounded-md border border-input bg-background px-2 text-xs" value={r.stage_id||s.id} onChange={(e)=>move.mutate({id:r.id,next:e.target.value})}>{(stages.data??[]).map((next)=><option key={next.id} value={next.id}>{next.name}</option>)}</select></article>)}</div></section>)}</div> : pipeline ? <div className="flex gap-3 overflow-x-auto p-3">{(stages.data ?? []).map((s) => <section key={s.id} className="w-64 shrink-0 rounded-lg border border-border bg-muted/20 p-3"><div className="mb-3 flex items-center justify-between"><h3 className="text-sm font-semibold">{s.name}</h3><span className="text-xs text-muted-foreground">{grouped.get(s.id)?.length ?? 0}</span></div><div className="space-y-2">{(grouped.get(s.id) ?? []).map((r) => <article key={r.id} className="rounded-md border border-border bg-card p-3"><p className="text-sm font-semibold">{r.name}</p><p className="mt-1 text-xs text-muted-foreground">{r.company_name || r.email || "—"}</p>{tab === "deals" && <p className="mt-2 text-xs font-semibold">{Number(r.value || 0).toLocaleString()}</p>}<select aria-label={`Move ${r.name}`} className="mt-2 h-8 w-full rounded-md border border-input bg-background px-2 text-xs" value={r.stage_id || s.id} onChange={(e) => move.mutate({ id: r.id, next: e.target.value })}>{(stages.data ?? []).map((next) => <option key={next.id} value={next.id}>{next.name}</option>)}</select></article>)}</div></section>)}</div> :
        (rows.data ?? []).length ? <div className="divide-y divide-border">{(rows.data ?? []).map((r) => <div key={r.id} className="flex items-center justify-between gap-3 px-4 py-3"><div className="min-w-0"><p className="truncate text-sm font-medium">{r.name || r.title || r.body}</p><p className="truncate text-xs text-muted-foreground">{r.email || r.company_name || r.description || r.status || ""}</p></div><span className="shrink-0 text-xs text-muted-foreground">{r.due_at ? new Date(r.due_at).toLocaleString() : ""}</span></div>)}</div> :
        <div className="p-10 text-center text-sm text-muted-foreground">No {tab} yet. Create your first record above.</div>}</>}
      {pipeline === "leads" && !visibleLeads.length && <p className="p-8 text-center text-sm text-muted-foreground">No leads match these filters. Add a lead or import a CSV to get started.</p>}
      {create.isError && <p role="alert" className="px-4 pb-3 text-sm text-destructive">{create.error instanceof Error ? create.error.message : "Could not create record."}</p>}
    </Panel>
    <div className="mt-5"><EmailVerificationPanel /></div>
    <div className="mt-5 grid gap-5 lg:grid-cols-2">
      <Panel title="Email-to-CRM automation" testId="crm-email-automation">
        <div className="space-y-3 p-4">
          {([
            ["auto_create_contacts_from_replies", "Create contacts from campaign replies", "When an existing outreach lead replies, link or create their CRM contact."],
            ["auto_log_email_activity", "Log replies in contact activity", "Keep inbound email subject and a short preview in the contact timeline."],
            ["auto_create_tasks_for_positive_replies", "Create follow-up tasks for positive replies", "Reserved for a later automation phase; disabled until task rules are configured."],
          ] as const).map(([key, label, description]) => <label key={key} className="flex items-start gap-3 rounded-lg border border-border p-3">
            <input type="checkbox" className="mt-1" checked={settings.data?.[key] ?? false} disabled={saveSettings.isPending || key === "auto_create_tasks_for_positive_replies"} onChange={(e) => settings.data && saveSettings.mutate({ ...settings.data, [key]: e.target.checked })} />
            <span><span className="block text-sm font-medium">{label}</span><span className="mt-1 block text-xs text-muted-foreground">{description}</span></span>
          </label>)}
        </div>
      </Panel>
      <Panel title="Recent CRM activity" testId="crm-activity">
        <div className="divide-y divide-border">
          {(activityLog.data ?? []).map((item) => <div key={item.id} className="px-4 py-3"><p className="text-sm font-medium">{item.action.replaceAll("_", " ")}</p><p className="mt-1 text-xs text-muted-foreground">{item.entity_type} · {new Date(item.created_at).toLocaleString()}</p></div>)}
          {!activityLog.data?.length && <p className="p-5 text-sm text-muted-foreground">Activity will appear here as CRM records and email replies are updated.</p>}
        </div>
      </Panel>
    </div>
  </AppShell>;
}
