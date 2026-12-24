import { useEffect, useRef, useState, type FormEvent } from "react";
import { useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Activity, CheckCircle2, Copy, FileUp, Heart, Loader2, MoreHorizontal, Pause, Play, Plug, Plus, Server, SlidersHorizontal, Trash2, XCircle } from "lucide-react";
import { toast } from "sonner";
import { apiDelete, apiGet, apiPatch, apiPost } from "@/lib/api";
import type { ConnectionTest, DnsAuthDomain, PlacementResult, SeedInbox, Sender, SenderIn, SenderUpdate, User, WorkspaceUpdate } from "@/lib/types";
import { SENDER_STATUS, errMsg, fmt, timeAgo } from "@/lib/format";
import AppShell, { PageHeader } from "@/components/AppShell";
import { EmptyState, Pill, RateBar, StatCard } from "@/components/ui-kit";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";

const PRESETS: Record<string, Partial<SenderIn> & { label: string; hint: string }> = {
  gmail: { label: "Google / Gmail", smtp_host: "smtp.gmail.com", smtp_port: 465, smtp_security: "ssl", imap_host: "imap.gmail.com", imap_port: 993, hint: "Enable 2-Step Verification, then create an App Password at myaccount.google.com/apppasswords." },
  outlook: { label: "Microsoft 365 / Outlook", smtp_host: "smtp.office365.com", smtp_port: 587, smtp_security: "starttls", imap_host: "outlook.office365.com", imap_port: 993, hint: "SMTP AUTH must be enabled for the mailbox in the Microsoft 365 admin center." },
  zoho: { label: "Zoho Mail", smtp_host: "smtp.zoho.com", smtp_port: 465, smtp_security: "ssl", imap_host: "imap.zoho.com", imap_port: 993, hint: "Generate an application-specific password in Zoho Accounts → Security." },
  custom: { label: "Custom SMTP / IMAP", hint: "Use the SMTP and IMAP details from your email provider." },
};

const EMPTY: SenderIn = {
  email: "", from_name: "", smtp_host: "smtp.gmail.com", smtp_port: 465, smtp_security: "ssl", smtp_user: "", smtp_pass: "",
  imap_host: "imap.gmail.com", imap_port: 993, imap_user: "", imap_pass: "", daily_limit: 40, signatures: [],
};


type CsvRow = Record<string, string>;

function parseCsv(text: string): CsvRow[] {
  const rows: string[][] = [];
  let row: string[] = [], cell = "", quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === '"' && quoted && text[i + 1] === '"') { cell += '"'; i++; }
    else if (ch === '"') quoted = !quoted;
    else if (ch === "," && !quoted) { row.push(cell.trim()); cell = ""; }
    else if ((ch === "\n" || ch === "\r") && !quoted) {
      if (ch === "\r" && text[i + 1] === "\n") i++;
      row.push(cell.trim()); cell = "";
      if (row.some((v) => v !== "")) rows.push(row);
      row = [];
    } else cell += ch;
  }
  row.push(cell.trim());
  if (row.some((v) => v !== "")) rows.push(row);
  if (rows.length < 2) return [];
  const headers = rows[0].map((h) => h.trim().toLowerCase().replace(/[\s-]+/g, "_"));
  return rows.slice(1).map((values) => Object.fromEntries(headers.map((h, i) => [h, values[i] ?? ""])));
}

const BULK_CSV_TEMPLATE = "email,from_name,smtp_host,smtp_port,smtp_security,smtp_user,smtp_pass,imap_host,imap_port,imap_user,imap_pass,daily_limit\nuser@example.com,Alex,smtp.gmail.com,465,ssl,user@example.com,APP_PASSWORD,imap.gmail.com,993,user@example.com,,40\n";

function BulkImportDialog({ open, onOpenChange, onImported }: { open: boolean; onOpenChange: (v: boolean) => void; onImported: () => void }) {
  const [rows, setRows] = useState<CsvRow[]>([]);
  const [fileName, setFileName] = useState("");
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState(0);
  const [results, setResults] = useState<{ email: string; ok: boolean; message: string }[]>([]);
  const inputRef = useRef<HTMLInputElement>(null);
  const downloadTemplate = () => {
    const blob = new Blob([BULK_CSV_TEMPLATE], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a"); a.href = url; a.download = "sender-accounts-template.csv"; a.click();
    URL.revokeObjectURL(url);
  };
  const loadFile = async (file?: File) => {
    if (!file) return;
    if (!file.name.toLowerCase().endsWith(".csv")) { toast.error("Please choose a CSV file"); return; }
    if (file.size > 2 * 1024 * 1024) { toast.error("CSV must be smaller than 2 MB"); return; }
    const parsed = parseCsv(await file.text());
    if (!parsed.length) { toast.error("No account rows found in this CSV"); return; }
    if (parsed.length > 100) { toast.error("Import is limited to 100 accounts per batch"); return; }
    const required = ["email", "smtp_host", "smtp_port", "smtp_security", "smtp_pass", "imap_host", "imap_port"];
    const missing = required.filter((h) => !(h in parsed[0]));
    if (missing.length) { toast.error("Missing CSV columns: " + missing.join(", ")); return; }
    setRows(parsed); setFileName(file.name); setResults([]); setProgress(0);
  };
  const importRows = async () => {
    setBusy(true); setResults([]); setProgress(0);
    const completed: { email: string; ok: boolean; message: string }[] = [];
    for (let i = 0; i < rows.length; i++) {
      const r = rows[i];
      const email = (r.email || "").trim().toLowerCase();
      try {
        if (!email || !r.smtp_pass?.trim() || !r.smtp_host?.trim() || !r.imap_host?.trim()) throw new Error("Email, SMTP password, SMTP host and IMAP host are required");
        const security = (r.smtp_security || "ssl").trim().toLowerCase();
        if (!["ssl", "starttls", "none"].includes(security)) throw new Error("smtp_security must be ssl, starttls or none");
        const payload: SenderIn = {
          email, from_name: r.from_name || "", smtp_host: r.smtp_host.trim(), smtp_port: Number(r.smtp_port || 465),
          smtp_security: security as SenderIn["smtp_security"], smtp_user: r.smtp_user?.trim() || email, smtp_pass: r.smtp_pass.trim(),
          imap_host: r.imap_host.trim(), imap_port: Number(r.imap_port || 993), imap_user: r.imap_user?.trim() || r.smtp_user?.trim() || email,
          imap_pass: r.imap_pass?.trim() || r.smtp_pass.trim(), daily_limit: Math.min(2000, Math.max(1, Number(r.daily_limit || 40))),
          signatures: [],
        };
        if (!Number.isInteger(payload.smtp_port) || payload.smtp_port < 1 || payload.smtp_port > 65535) throw new Error("Invalid SMTP port");
        if (!Number.isInteger(payload.imap_port) || payload.imap_port < 1 || payload.imap_port > 65535) throw new Error("Invalid IMAP port");
        await apiPost<Sender>("/senders", payload);
        completed.push({ email, ok: true, message: "Account added" });
      } catch (e) {
        completed.push({ email: email || `Row ${i + 2}`, ok: false, message: errMsg(e) });
      }
      setProgress(i + 1); setResults([...completed]);
    }
    setBusy(false);
    const added = completed.filter((x) => x.ok).length;
    if (added) onImported();
    toast.success(`${added} of ${rows.length} sender accounts imported`);
  };
  const close = (v: boolean) => { if (!busy) { onOpenChange(v); if (!v) { setRows([]); setResults([]); setFileName(""); setProgress(0); } } };
  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent className="max-h-[92vh] overflow-y-auto sm:max-w-2xl" data-testid="bulk-import-senders-dialog">
        <DialogHeader>
          <DialogTitle>Bulk import sender accounts</DialogTitle>
          <DialogDescription>Upload a CSV containing each mailbox's SMTP sending and IMAP reply-sync settings. Up to 100 accounts per batch.</DialogDescription>
        </DialogHeader>
        <div className="space-y-4 py-3">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-background p-3">
            <div><p className="text-sm font-medium">CSV format</p><p className="text-xs text-muted-foreground">Download the template and fill one row per inbox.</p></div>
            <Button type="button" variant="outline" size="sm" onClick={downloadTemplate} data-testid="download-sender-csv-template">Download CSV template</Button>
          </div>
          <input ref={inputRef} type="file" accept=".csv,text/csv" className="hidden" onChange={(e) => loadFile(e.target.files?.[0])} data-testid="sender-csv-file-input" />
          <Button type="button" variant="outline" className="w-full" onClick={() => inputRef.current?.click()} disabled={busy} data-testid="choose-sender-csv"><FileUp className="size-4" /> {fileName || "Choose CSV file"}</Button>
          <p className="text-xs text-muted-foreground">Required columns: email, smtp_host, smtp_port, smtp_security, smtp_pass, imap_host, imap_port. Optional: from_name, smtp_user, imap_user, imap_pass, daily_limit. Leave imap_pass blank to reuse smtp_pass.</p>
          {rows.length > 0 && <div className="rounded-lg border border-border p-3">
            <div className="flex items-center justify-between"><p className="text-sm font-medium">{rows.length} accounts ready</p><span className="text-xs text-muted-foreground">{progress}/{rows.length} processed</span></div>
            <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-muted"><div className="h-full bg-cyan-500 transition-all" style={{ width: `${progress / rows.length * 100}%` }} /></div>
            <div className="mt-3 max-h-48 space-y-1 overflow-y-auto">
              {rows.slice(0, 8).map((r, i) => <p key={i} className="truncate font-mono text-xs text-muted-foreground">{r.email || `Row ${i + 2}`}</p>)}
              {rows.length > 8 && <p className="text-xs text-muted-foreground">and {rows.length - 8} more…</p>}
            </div>
          </div>}
          {results.length > 0 && <div className="max-h-56 space-y-2 overflow-y-auto rounded-lg border border-border p-3">
            <p className="text-sm font-semibold">Import results · {results.filter((x) => x.ok).length} added · {results.filter((x) => !x.ok).length} failed</p>
            {results.map((r, i) => <div key={i} className="flex items-start gap-2 text-xs"><span className={r.ok ? "text-emerald-400" : "text-red-400"}>{r.ok ? "✓" : "✕"}</span><div className="min-w-0"><p className="truncate font-mono">{r.email}</p><p className="text-muted-foreground">{r.message}</p></div></div>)}
          </div>}
          <p className="text-xs text-muted-foreground">Passwords are sent to your backend over HTTPS and encrypted before being stored. The import adds accounts; it does not send email or automatically test credentials. Test each imported inbox before assigning it to a live campaign.</p>
        </div>
        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => close(false)} disabled={busy}>{results.length ? "Close" : "Cancel"}</Button>
          <Button type="button" onClick={importRows} disabled={busy || rows.length === 0 || results.length === rows.length} data-testid="import-sender-accounts-button">
            {busy && <Loader2 className="size-4 animate-spin" />} Import {rows.length || ""} accounts
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

// Sending health visuals ---------------------------------------------------
function healthTone(score: number): { color: string; dot: string; label: string } {
  if (score >= 85) return { color: "text-emerald-300", dot: "bg-emerald-400", label: "Excellent" };
  if (score >= 65) return { color: "text-cyan", dot: "bg-cyan-400", label: "Healthy" };
  if (score >= 40) return { color: "text-amber-300", dot: "bg-amber-400", label: "Watch" };
  return { color: "text-red-300", dot: "bg-red-400", label: "At risk" };
}

function SendingHealthBadge({ s }: { s: Sender }) {
  const t = healthTone(s.sending_health);
  const tip = s.sent_14d
    ? `Last 14 days: ${s.sent_14d} sent · ${s.bounce_rate_14d}% bounced · ${s.reply_rate_14d}% replied`
    : "No sends yet in the last 14 days — neutral score";
  return (
    <div className="rounded-lg border border-border bg-background p-3" data-testid={`sender-health-${s.id}`}>
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-[11px] font-medium uppercase tracking-wider text-muted-foreground">
          <Activity className="size-3" /> Sending health
        </span>
        <span className={`font-mono text-base font-semibold ${t.color}`} data-testid={`sender-health-score-${s.id}`}>{s.sending_health}</span>
      </div>
      <div className="mt-2 h-1 overflow-hidden rounded-full bg-muted">
        <div className={`h-full ${t.dot} transition-all`} style={{ width: `${s.sending_health}%` }} />
      </div>
      <p className="mt-1.5 text-[11px] text-muted-foreground">{tip}</p>
    </div>
  );
}

function EditLimitsDialog({ sender, onClose }: { sender: Sender | null; onClose: () => void }) {
  const qc = useQueryClient();
  const [v, setV] = useState({ daily_limit: 40, from_name: "", signatures: "" });
  const [loadedFor, setLoadedFor] = useState<string | null>(null);
  if (sender && loadedFor !== sender.id) {
    setLoadedFor(sender.id);
    setV({ daily_limit: sender.daily_limit, from_name: sender.from_name, signatures: (sender.signatures ?? []).join("\n---\n") });
  }
  const save = useMutation({
    mutationFn: () => {
      const sigs = v.signatures.split(/\n-{3,}\n/).map((x) => x.trim()).filter(Boolean).slice(0, 5);
      const payload: SenderUpdate = { from_name: v.from_name, daily_limit: v.daily_limit, signatures: sigs };
      return apiPatch<Sender>(`/senders/${sender?.id}`, payload);
    },
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["senders"] }); toast.success("Inbox settings saved"); onClose(); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const sigCount = v.signatures.split(/\n-{3,}\n/).map((x) => x.trim()).filter(Boolean).length;
  return (
    <Dialog open={!!sender} onOpenChange={(o) => { if (!o) { onClose(); setLoadedFor(null); } }}>
      <DialogContent className="max-h-[92vh] overflow-y-auto sm:max-w-md scroll-thin" data-testid="edit-sender-dialog">
        <DialogHeader>
          <DialogTitle>Inbox settings</DialogTitle>
          <DialogDescription className="font-mono">{sender?.email}</DialogDescription>
        </DialogHeader>
        <div className="my-4 space-y-4">
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5"><Label>From name</Label><Input value={v.from_name} onChange={(e) => setV({ ...v, from_name: e.target.value })} data-testid="edit-sender-from-name-input" /></div>
            <div className="space-y-1.5"><Label>Max per day</Label><Input type="number" min={1} max={2000} value={v.daily_limit} onChange={(e) => setV({ ...v, daily_limit: Math.max(1, Number(e.target.value) || 1) })} data-testid="edit-sender-daily-limit-input" /></div>
          </div>
          <div className="space-y-1.5 rounded-lg border border-border bg-background p-4" data-testid="edit-sender-signatures-fieldset">
            <Label>Signatures <span className="font-normal text-muted-foreground">· 1–5, rotated per lead</span></Label>
            <Textarea
              rows={6}
              value={v.signatures}
              onChange={(e) => setV({ ...v, signatures: e.target.value })}
              placeholder={"Alex\nFounder, Northwind\n\n---\n\nAlex Morgan\nnorthwind.com"}
              className="font-mono text-[12px] leading-relaxed"
              data-testid="edit-sender-signatures-input"
            />
            <p className="text-xs text-muted-foreground">
              Separate signatures with a line of three dashes (<span className="font-mono">---</span>). Each lead keeps the same signature across follow-ups. <span className="font-mono text-foreground/75">{sigCount}</span> signature{sigCount === 1 ? "" : "s"} ready.
              <br />Leave empty to inherit the <span className="font-mono text-foreground/80">workspace default signature</span>.
            </p>
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose} data-testid="edit-sender-cancel">Cancel</Button>
          <Button onClick={() => save.mutate()} disabled={save.isPending} data-testid="edit-sender-save">{save.isPending && <Loader2 className="size-4 animate-spin" />}Save</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

// -------- Workspace signature card -----------------------------------------
function WorkspaceSignatureHint() {
  const me = useQuery({ queryKey: ["me"], queryFn: () => apiGet<User>("/auth/me") });
  const sig = (me.data?.default_signature || "").trim();
  if (!sig) return null;
  return (
    <div className="rounded-lg border border-cyan-500/25 bg-cyan-500/[0.04] p-3 text-xs text-cyan-100/90" data-testid="workspace-signature-hint">
      <p className="font-medium text-cyan">Workspace signature will be used</p>
      <p className="mt-0.5 text-muted-foreground">This inbox will inherit the default signature below until you give it one of its own.</p>
      <pre className="mt-2 whitespace-pre-wrap font-mono text-[11px] text-foreground/75">{sig}</pre>
    </div>
  );
}

function WorkspaceSignatureCard() {
  const qc = useQueryClient();
  const me = useQuery({ queryKey: ["me"], queryFn: () => apiGet<User>("/auth/me") });
  const [sig, setSig] = useState<string | null>(null);
  const [applyAll, setApplyAll] = useState(false);
  const value = sig ?? me.data?.default_signature ?? "";
  const dirty = me.data ? value !== (me.data.default_signature || "") : false;
  const save = useMutation({
    mutationFn: () => {
      const payload: WorkspaceUpdate = { default_signature: value, apply_signature_to_all_inboxes: applyAll };
      return apiPatch<User>("/auth/workspace", payload);
    },
    onSuccess: (u) => {
      qc.setQueryData(["me"], u);
      qc.invalidateQueries({ queryKey: ["senders"] });
      toast.success(applyAll ? "Signature saved and applied to every inbox" : "Workspace signature saved");
      setSig(u.default_signature);
      setApplyAll(false);
    },
    onError: (e) => toast.error(errMsg(e)),
  });
  return (
    <div className="mb-6 rounded-xl border border-border bg-panel p-5" data-testid="workspace-signature-card">
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="flex items-center gap-1.5 font-heading text-sm font-semibold text-foreground">
            <Copy className="size-4 text-cyan" /> Workspace default signature
          </p>
          <p className="mt-0.5 text-xs text-muted-foreground">
            Appended automatically on any inbox that has no signatures of its own. One place to update every mailbox at once.
          </p>
        </div>
      </div>
      <Textarea
        rows={5}
        value={value}
        onChange={(e) => setSig(e.target.value)}
        placeholder={"Alex Morgan\nFounder, Northwind\nnorthwind.com"}
        className="mt-4 font-mono text-[12px] leading-relaxed"
        data-testid="workspace-signature-input"
      />
      <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
        <label className="flex cursor-pointer items-center gap-2 text-xs text-muted-foreground">
          <input
            type="checkbox"
            className="size-3.5 accent-cyan-500"
            checked={applyAll}
            onChange={(e) => setApplyAll(e.target.checked)}
            data-testid="workspace-signature-apply-all"
          />
          Also replace per-inbox signatures with this one
        </label>
        <Button
          size="sm"
          onClick={() => save.mutate()}
          disabled={save.isPending || (!dirty && !applyAll)}
          data-testid="workspace-signature-save"
        >
          {save.isPending && <Loader2 className="size-4 animate-spin" />} Save signature
        </Button>
      </div>
    </div>
  );
}

function TestResult({ r, authType = "smtp" }: { r: ConnectionTest; authType?: string }) {
  const row = (ok: boolean, label: string, err: string) => (
    <div className="flex items-start gap-2 text-sm">
      {ok ? <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-emerald-400" /> : <XCircle className="mt-0.5 size-4 shrink-0 text-red-400" />}
      <div><p className={ok ? "text-emerald-300" : "text-red-300"}>{label} {ok ? "connected" : "failed"}</p>{!ok && err && <p className="text-xs text-muted-foreground">{err}</p>}</div>
    </div>
  );
  return (
    <div className="space-y-2 rounded-lg border border-border bg-background p-3" data-testid="connection-test-result">
      {row(r.smtp_ok, authType === "google_oauth" ? "Gmail API (sending)" : "SMTP (sending)", r.smtp_error)}
      {row(r.imap_ok, authType === "google_oauth" ? "Gmail API (reply sync)" : "IMAP (reply sync)", r.imap_error)}
    </div>
  );
}

function AddSenderDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (v: boolean) => void }) {
  const qc = useQueryClient();
  const [preset, setPreset] = useState("gmail");
  const [f, setF] = useState<SenderIn>(EMPTY);
  const [result, setResult] = useState<ConnectionTest | null>(null);
  const set = <K extends keyof SenderIn>(k: K, v: SenderIn[K]) => setF((p) => ({ ...p, [k]: v }));
  const payload = (): SenderIn => ({ ...f, smtp_user: f.smtp_user || f.email, imap_user: f.imap_user || f.smtp_user || f.email, imap_pass: f.imap_pass || f.smtp_pass });
  const test = useMutation({
    mutationFn: () => apiPost<ConnectionTest>("/senders/test", payload()),
    onSuccess: setResult,
    onError: (e) => toast.error(errMsg(e)),
  });
  const create = useMutation({
    mutationFn: () => apiPost<Sender>("/senders", payload()),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["senders"] });
      toast.success("Sender account connected");
      onOpenChange(false);
      setF(EMPTY);
      setResult(null);
    },
    onError: (e) => toast.error(errMsg(e)),
  });
  const applyPreset = (k: string) => {
    setPreset(k);
    const p = PRESETS[k];
    setF((prev) => ({ ...prev, ...(k === "custom" ? {} : { smtp_host: p.smtp_host!, smtp_port: p.smtp_port!, smtp_security: p.smtp_security!, imap_host: p.imap_host!, imap_port: p.imap_port! }) }));
  };
  const submit = (e: FormEvent) => { e.preventDefault(); create.mutate(); };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[92vh] overflow-y-auto sm:max-w-2xl scroll-thin" data-testid="add-sender-dialog">
        <form onSubmit={submit}>
          <DialogHeader>
            <DialogTitle>Connect a sender account</DialogTitle>
            <DialogDescription>{PRESETS[preset].hint}</DialogDescription>
          </DialogHeader>
          <div className="my-5 space-y-5">
            <Button type="button" variant="outline" className="w-full justify-center gap-2 border-blue-500/40" onClick={() => { window.location.assign("/api/senders/google/oauth/start"); }} data-testid="connect-google-oauth-button">
              <span className="grid size-5 place-items-center rounded-full bg-white text-xs font-bold text-blue-600">G</span>
              Continue with Google
            </Button>
            <p className="text-center text-xs text-muted-foreground">Existing OAuth connection. To use Gmail SMTP instead, select Google / Gmail below and enter a Google App Password.</p>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              {Object.entries(PRESETS).map(([k, p]) => (
                <button key={k} type="button" onClick={() => applyPreset(k)} data-testid={`sender-preset-${k}`}
                  className={`rounded-lg border px-3 py-2 text-left text-xs font-medium transition-colors duration-150 ${preset === k ? "border-blue-500/60 bg-blue-600/10 text-white" : "border-border text-muted-foreground hover:border-foreground/20"}`}>
                  {p.label}
                </button>
              ))}
            </div>
            <div className="grid gap-3 sm:grid-cols-3">
              <div className="space-y-1.5 sm:col-span-2"><Label>Email address</Label><Input type="email" required value={f.email} onChange={(e) => set("email", e.target.value)} placeholder="you@yourdomain.com" data-testid="sender-email-input" /></div>
              <div className="space-y-1.5"><Label>Daily limit</Label><Input type="number" min={1} max={2000} value={f.daily_limit} onChange={(e) => set("daily_limit", Number(e.target.value) || 1)} data-testid="sender-daily-limit-input" /></div>
              <div className="space-y-1.5 sm:col-span-3"><Label>From name</Label><Input value={f.from_name} onChange={(e) => set("from_name", e.target.value)} placeholder="Alex Morgan" data-testid="sender-from-name-input" /></div>
            </div>
            <fieldset className="space-y-3 rounded-lg border border-border p-4">
              <legend className="px-1 text-[11px] font-semibold uppercase tracking-[0.07em] text-muted-foreground">SMTP · sending</legend>
              <div className="grid gap-3 sm:grid-cols-6">
                <div className="space-y-1.5 sm:col-span-3"><Label>Host</Label><Input required value={f.smtp_host} onChange={(e) => set("smtp_host", e.target.value)} data-testid="sender-smtp-host-input" /></div>
                <div className="space-y-1.5"><Label>Port</Label><Input type="number" required value={f.smtp_port} onChange={(e) => set("smtp_port", Number(e.target.value))} data-testid="sender-smtp-port-input" /></div>
                <div className="space-y-1.5 sm:col-span-2">
                  <Label>Security</Label>
                  <Select value={f.smtp_security} onValueChange={(v: string) => set("smtp_security", v as SenderIn["smtp_security"])}>
                    <SelectTrigger className="w-full" data-testid="sender-smtp-security-select"><SelectValue>{(v) => ({ ssl: "SSL/TLS", starttls: "STARTTLS", none: "None" })[v as string]}</SelectValue></SelectTrigger>
                    <SelectContent><SelectItem value="starttls">STARTTLS</SelectItem><SelectItem value="ssl">SSL/TLS</SelectItem><SelectItem value="none">None</SelectItem></SelectContent>
                  </Select>
                </div>
                <div className="space-y-1.5 sm:col-span-3"><Label>Username</Label><Input value={f.smtp_user} onChange={(e) => set("smtp_user", e.target.value)} placeholder="Defaults to email" data-testid="sender-smtp-user-input" /></div>
                <div className="space-y-1.5 sm:col-span-3"><Label>Password / app password</Label><Input type="password" required value={f.smtp_pass} onChange={(e) => set("smtp_pass", e.target.value)} data-testid="sender-smtp-pass-input" /></div>
              </div>
            </fieldset>
            <fieldset className="space-y-3 rounded-lg border border-border p-4">
              <legend className="px-1 text-[11px] font-semibold uppercase tracking-[0.07em] text-muted-foreground">IMAP · reply sync (SSL)</legend>
              <div className="grid gap-3 sm:grid-cols-6">
                <div className="space-y-1.5 sm:col-span-4"><Label>Host</Label><Input value={f.imap_host} onChange={(e) => set("imap_host", e.target.value)} placeholder="Leave empty to skip reply sync" data-testid="sender-imap-host-input" /></div>
                <div className="space-y-1.5 sm:col-span-2"><Label>Port</Label><Input type="number" value={f.imap_port} onChange={(e) => set("imap_port", Number(e.target.value))} data-testid="sender-imap-port-input" /></div>
                <div className="space-y-1.5 sm:col-span-3"><Label>Username</Label><Input value={f.imap_user} onChange={(e) => set("imap_user", e.target.value)} placeholder="Same as SMTP" data-testid="sender-imap-user-input" /></div>
                <div className="space-y-1.5 sm:col-span-3"><Label>Password</Label><Input type="password" value={f.imap_pass} onChange={(e) => set("imap_pass", e.target.value)} placeholder="Same as SMTP" data-testid="sender-imap-pass-input" /></div>
              </div>
            </fieldset>
            <WorkspaceSignatureHint />
            {result && <TestResult r={result} />}
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => test.mutate()} disabled={test.isPending || !f.email || !f.smtp_pass} data-testid="sender-test-connection-button">
              {test.isPending ? <Loader2 className="size-4 animate-spin" /> : <Plug className="size-4" />} Test connection
            </Button>
            <Button type="submit" disabled={create.isPending} data-testid="sender-save-button">
              {create.isPending && <Loader2 className="size-4 animate-spin" />} Connect account
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}


function PlacementPanel({ senders }: { senders: Sender[] }) {
  const qc = useQueryClient();
  const [seedEmail, setSeedEmail] = useState("");
  const [seedLabel, setSeedLabel] = useState("");
  const [senderId, setSenderId] = useState("");
  const seeds = useQuery({ queryKey: ["placement-seeds"], queryFn: () => apiGet<SeedInbox[]>("/placement/seeds") });
  const results = useQuery({
    queryKey: ["placement-results"],
    queryFn: () => apiGet<{ results: PlacementResult[]; summary: Record<string, Record<string, number>> }>("/placement/results"),
  });
  const inv = () => { qc.invalidateQueries({ queryKey: ["placement-seeds"] }); qc.invalidateQueries({ queryKey: ["placement-results"] }); };
  const addSeed = useMutation({
    mutationFn: () => apiPost<SeedInbox>("/placement/seeds", { email: seedEmail.trim(), label: seedLabel.trim() }),
    onSuccess: () => { setSeedEmail(""); setSeedLabel(""); inv(); toast.success("Seed inbox added"); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const delSeed = useMutation({
    mutationFn: (id: string) => apiDelete(`/placement/seeds/${id}`),
    onSuccess: () => { inv(); toast.success("Seed removed"); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const run = useMutation({
    mutationFn: () => apiPost<{ run_id: string; results: PlacementResult[] }>("/placement/run", { sender_id: senderId }),
    onSuccess: (r) => { inv(); toast.success(`Placement test sent to ${r.results.length} seed inbox(es) — mark where each landed`); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const mark = useMutation({
    mutationFn: ({ id, result }: { id: string; result: PlacementResult["result"] }) => apiPatch(`/placement/results/${id}`, { result }),
    onSuccess: () => inv(),
    onError: (e) => toast.error(errMsg(e)),
  });
  const activeSenders = senders.filter((x) => x.status === "active");
  return (
    <div className="mb-6 rounded-xl border border-border bg-panel p-4" data-testid="placement-panel">
      <p className="text-sm font-semibold">Placement seed test</p>
      <p className="mt-1 text-xs text-muted-foreground">Add seed inboxes you own, send one plain-text test from a sender, then mark where it landed. Results are never guessed — unmarked tests stay pending.</p>
      <div className="mt-3 flex flex-wrap items-end gap-2">
        <div className="space-y-1"><Label>Seed email</Label><Input type="email" value={seedEmail} onChange={(e) => setSeedEmail(e.target.value)} placeholder="you@gmail.com" data-testid="placement-seed-email" /></div>
        <div className="space-y-1"><Label>Label</Label><Input value={seedLabel} onChange={(e) => setSeedLabel(e.target.value)} placeholder="Personal Gmail" data-testid="placement-seed-label" /></div>
        <Button variant="outline" onClick={() => addSeed.mutate()} disabled={!seedEmail.trim() || addSeed.isPending} data-testid="placement-add-seed">Add seed</Button>
        <div className="space-y-1"><Label>Send from</Label>
          <Select value={senderId} onValueChange={setSenderId}>
            <SelectTrigger className="w-64" data-testid="placement-sender-select"><SelectValue placeholder="Choose sender inbox">{(v) => activeSenders.find((x) => x.id === v)?.email}</SelectValue></SelectTrigger>
            <SelectContent>{activeSenders.map((x) => <SelectItem key={x.id} value={x.id}>{x.email}</SelectItem>)}</SelectContent>
          </Select>
        </div>
        <Button onClick={() => run.mutate()} disabled={!senderId || !(seeds.data?.length) || run.isPending} data-testid="placement-run">
          {run.isPending && <Loader2 className="size-4 animate-spin" />}Run placement test
        </Button>
      </div>
      {(seeds.data?.length ?? 0) > 0 && (
        <div className="mt-3 flex flex-wrap gap-1.5" data-testid="placement-seed-list">
          {seeds.data!.map((seed) => (
            <span key={seed.id} className="inline-flex items-center gap-1.5 rounded-md border border-border bg-background px-2 py-1 text-xs">
              <span className="font-mono">{seed.email}</span>
              <Pill cls="border-border bg-muted text-muted-foreground">{seed.provider}</Pill>
              {seed.label && <span className="text-muted-foreground">{seed.label}</span>}
              <button type="button" aria-label={`Remove seed ${seed.email}`} onClick={() => delSeed.mutate(seed.id)} data-testid={`placement-delete-seed-${seed.id}`}><Trash2 className="size-3.5 text-muted-foreground" /></button>
            </span>
          ))}
        </div>
      )}
      {(results.data?.results?.length ?? 0) > 0 && (
        <div className="mt-4 space-y-2" data-testid="placement-results">
          {Object.entries(results.data!.summary).map(([k, v]) => (
            <p key={k} className="font-mono text-[11px] text-muted-foreground">{k}: {v.inbox ?? 0} inbox · {v.spam ?? 0} spam · {v.missing ?? 0} missing · {v.pending ?? 0} pending</p>
          ))}
          <div className="overflow-x-auto scroll-thin">
            <table className="w-full text-xs">
              <thead className="text-left text-muted-foreground"><tr><th className="py-1.5 pr-3 font-medium">Sender domain</th><th className="py-1.5 pr-3 font-medium">Seed</th><th className="py-1.5 pr-3 font-medium">Sent</th><th className="py-1.5 font-medium">Landed in</th></tr></thead>
              <tbody>
                {results.data!.results.slice(0, 20).map((r) => (
                  <tr key={r.id} className="border-t border-border/60" data-testid={`placement-result-${r.id}`}>
                    <td className="py-1.5 pr-3 font-mono">{r.sender_domain}</td>
                    <td className="py-1.5 pr-3 font-mono">{r.seed_email} <span className="text-muted-foreground">({r.seed_provider})</span>{r.error && <span className="block text-red-300">{r.error}</span>}</td>
                    <td className="py-1.5 pr-3 text-muted-foreground">{timeAgo(r.sent_at)}</td>
                    <td className="py-1.5">
                      <div className="flex gap-1">
                        {(["inbox", "spam", "missing", "pending"] as const).map((v) => (
                          <button key={v} type="button" onClick={() => mark.mutate({ id: r.id, result: v })} data-testid={`placement-mark-${r.id}-${v}`}
                            className={`rounded-md border px-2 py-0.5 capitalize ${r.result === v ? "border-cyan-500/50 bg-cyan-500/10 text-cyan" : "border-input text-muted-foreground hover:text-foreground"}`}>{v}</button>
                        ))}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

export default function SenderAccounts() {
  const qc = useQueryClient();
  const [params, setParams] = useSearchParams();
  const [open, setOpenRaw] = useState(params.get("connect") === "1");
  const [bulkImportOpen, setBulkImportOpen] = useState(false);
  useEffect(() => { if (params.get("connect") === "1") setOpenRaw(true); }, [params]);
  const setOpen = (v: boolean) => { setOpenRaw(v); if (!v && params.get("connect")) setParams({}); };
  const [testRes, setTestRes] = useState<{ id: string; r: ConnectionTest } | null>(null);
  const [editing, setEditing] = useState<Sender | null>(null);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [bulkEditOpen, setBulkEditOpen] = useState(false);
  const [bulkDailyLimit, setBulkDailyLimit] = useState(40);
  const senders = useQuery({ queryKey: ["senders"], queryFn: () => apiGet<Sender[]>("/senders"), staleTime: 10_000, refetchOnWindowFocus: false });
  const dnsAuth = useQuery({ queryKey: ["dns-auth"], queryFn: () => apiGet<{ domains: DnsAuthDomain[] }>("/senders/dns-auth"), staleTime: 300_000, refetchOnWindowFocus: false });
  const inv = () => qc.invalidateQueries({ queryKey: ["senders"] });
  useEffect(() => {
    const status = params.get("google_oauth");
    if (!status) return;
    if (status === "connected") {
      toast.success("Gmail connected with Google OAuth");
      qc.invalidateQueries({ queryKey: ["senders"] });
    } else {
      const reason = params.get("reason");
      const message = reason === "consent_denied" ? "Google authorization was cancelled."
        : reason === "state_expired" ? "Google authorization expired. Please try again."
        : "Could not connect Gmail. Check the Google OAuth configuration and try again.";
      toast.error(message);
    }
    const next = new URLSearchParams(params);
    next.delete("google_oauth");
    next.delete("reason");
    setParams(next, { replace: true });
  }, [params, setParams, qc]);
  const patch = useMutation({
    mutationFn: ({ id, body }: { id: string; body: Partial<Pick<Sender, "status" | "daily_limit" | "guardrail_enabled">> }) => apiPatch<Sender>(`/senders/${id}`, body),
    onSuccess: () => { inv(); toast.success("Sender updated"); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const resumeGuardrail = useMutation({
    mutationFn: (id: string) => apiPost<Sender>(`/senders/${id}/guardrail/resume`),
    onSuccess: () => { inv(); toast.success("Inbox resumed from guardrail rest"); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const del = useMutation({
    mutationFn: (id: string) => apiDelete(`/senders/${id}`),
    onSuccess: () => { inv(); toast.success("Sender removed"); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const test = useMutation({
    mutationFn: (id: string) => apiPost<ConnectionTest>(`/senders/${id}/test`),
    onSuccess: (r, id) => { setTestRes({ id, r }); inv(); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const bulkSave = useMutation({
    mutationFn: async () => Promise.all(selectedIds.map((id) => apiPatch<Sender>(`/senders/${id}`, { daily_limit: bulkDailyLimit }))),
    onSuccess: () => {
      inv();
      toast.success(`Daily limit updated for ${selectedIds.length} inboxes`);
      setSelectedIds([]);
      setBulkEditOpen(false);
    },
    onError: (e) => toast.error(errMsg(e)),
  });
  const list = senders.isError ? [] : senders.data ?? [];
  const cap = list.reduce((a, s) => a + s.effective_limit, 0);
  const today = list.reduce((a, s) => a + s.sent_today, 0);
  const healthy = list.filter((s) => s.status === "active" || s.status === "demo").length;

  return (
    <AppShell>
      <PageHeader
        title="Sender Accounts"
        subtitle="The inboxes your campaigns send from and sync replies into."
        actions={<div className="flex flex-wrap gap-2">{selectedIds.length > 0 && <Button variant="outline" onClick={() => { setBulkDailyLimit(list.find((s) => selectedIds.includes(s.id))?.daily_limit ?? 40); setBulkEditOpen(true); }} data-testid="bulk-edit-senders-button"><SlidersHorizontal className="size-4" /> Edit {selectedIds.length} selected</Button>}<Button variant="outline" onClick={() => setBulkImportOpen(true)} data-testid="bulk-import-senders-button"><FileUp className="size-4" /> Bulk import</Button><Button onClick={() => setOpen(true)} data-testid="add-sender-button"><Plus className="size-4" /> Connect inbox</Button></div>}
      />
      <div className="mb-6 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatCard testId="senders-kpi-total" label="Connected inboxes" value={fmt(list.length)} icon={Server} />
        <StatCard testId="senders-kpi-healthy" label="Healthy" value={`${healthy}/${list.length}`} icon={CheckCircle2} accent="text-emerald-300" />
        <StatCard testId="senders-kpi-capacity" label="Daily capacity" value={fmt(cap)} sub="emails / day" />
        <StatCard testId="senders-kpi-today" label="Sent today" value={fmt(today)} sub={`${cap ? ((today / cap) * 100).toFixed(0) : 0}% of capacity`} />
      </div>

      <WorkspaceSignatureCard />
      <PlacementPanel senders={list} />

      {(dnsAuth.data?.domains?.length ?? 0) > 0 && (
        <div className="mb-6 rounded-xl border border-border bg-panel p-4" data-testid="dns-auth-panel">
          <p className="mb-2 text-sm font-semibold">Domain authentication (SPF / DKIM / DMARC / MX)</p>
          <p className="mb-2 text-xs text-muted-foreground">Warmup is not built in — a self-owned pool can't match a large external warmup network. Connect inboxes to an external warmup service and track it per inbox (warmup_provider / warmup_status).</p>
          <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-3">
            {dnsAuth.data!.domains.map((d) => (
              <div key={d.domain} className="rounded-lg border border-border bg-background p-3 text-xs" data-testid={`dns-auth-${d.domain}`}>
                <p className="font-mono font-medium">{d.domain} <span className="text-muted-foreground">· {d.inboxes} inboxes · {d.overall}</span></p>
                <p className="mt-1 text-muted-foreground">SPF {d.spf} · DKIM {d.dkim} · DMARC {d.dmarc} · MX {d.mx}</p>
                {(d.overall !== "pass") && <p className="mt-1 text-amber-500">{Object.entries(d.details).filter(([k]) => ["spf","dkim","dmarc","mx"].includes(k)).map(([k, v]) => `${k.toUpperCase()}: ${v}`).join(" · ")}</p>}
              </div>
            ))}
          </div>
        </div>
      )}

      {senders.data && list.length === 0 ? (
        <EmptyState icon={Server} testId="senders-empty" title="Connect your first inbox" body="Add any Gmail, Outlook or custom-domain mailbox with SMTP + IMAP credentials."
          action={<Button onClick={() => setOpen(true)} data-testid="empty-add-sender-button"><Plus className="size-4" />Connect inbox</Button>} />
      ) : (
        <div className="overflow-hidden rounded-xl border border-border bg-panel animate-fade-up" data-testid="senders-table-wrap">
          <div className="overflow-x-auto scroll-thin">
            <table className="w-full text-sm" data-testid="senders-table">
              <thead className="bg-background/40 text-left text-[11px] uppercase tracking-[0.07em] text-muted-foreground">
                <tr className="border-b border-border">
                  <th className="w-10 px-3 py-3"><input type="checkbox" aria-label="Select all inboxes" checked={list.length > 0 && selectedIds.length === list.length} onChange={(e) => setSelectedIds(e.target.checked ? list.map((s) => s.id) : [])} data-testid="select-all-senders" /></th>
                  <th className="px-5 py-3 font-semibold">Inbox</th>
                  <th className="px-3 py-3 font-semibold">Vendor</th>
                  <th className="px-3 py-3 font-semibold">Daily limit</th>
                  <th className="px-3 py-3 font-semibold">Sending health</th>
                  <th className="px-3 py-3 font-semibold">Status</th>
                  <th className="px-3 py-3 font-semibold">Replies</th>
                  <th className="px-3 py-3 font-semibold">IMAP sync</th>
                  <th className="px-3 py-3" />
                </tr>
              </thead>
              <tbody>
                {list.map((s, i) => {
                  const t = healthTone(s.sending_health);
                  const vendor = s.auth_type === "google_oauth" ? "Google OAuth" : s.smtp_host.replace(/^smtp\./, "");
                  const used = Math.min(100, (s.sent_today / Math.max(1, s.effective_limit)) * 100);
                  return (
                    <tr key={s.id} className="group border-b border-border/60 transition-colors hover:bg-foreground/[0.03] animate-fade-up" style={{ animationDelay: `${Math.min(i, 10) * 35}ms` }} data-testid={`sender-row-${s.id}`}>
                      <td className="px-3 py-3"><input type="checkbox" aria-label={`Select ${s.email}`} checked={selectedIds.includes(s.id)} onChange={(e) => setSelectedIds((prev) => e.target.checked ? [...prev, s.id] : prev.filter((id) => id !== s.id))} data-testid={`select-sender-${s.id}`} /></td>
                      <td className="px-5 py-3">
                        <p className="font-medium text-foreground">{s.from_name || s.email.split("@")[0]}</p>
                        <p className="truncate font-mono text-xs text-muted-foreground">{s.email}</p>
                      </td>
                      <td className="px-3 py-3">
                        <span className="inline-flex items-center gap-1.5 rounded-md border border-border bg-background px-2 py-1 text-xs text-foreground/80" data-testid={`sender-vendor-${s.id}`}>
                          {s.auth_type === "google_oauth" ? (
                            <span className="grid size-4 place-items-center rounded-full bg-white text-[10px] font-bold text-blue-600">G</span>
                          ) : (
                            <Server className="size-3.5 text-cyan" />
                          )}
                          <span className="truncate max-w-[140px]">{vendor}</span>
                        </span>
                        <span className="mt-1 block">
                          <Pill cls={s.provider === "google" ? "border-blue-500/30 bg-blue-500/10 text-blue-300" : s.provider === "microsoft" ? "border-sky-500/30 bg-sky-500/10 text-sky-300" : "border-border bg-muted text-muted-foreground"} testId={`sender-provider-${s.id}`}>
                            {s.provider === "google" ? "Google" : s.provider === "microsoft" ? "Microsoft" : "Other / SMTP"}
                          </Pill>
                        </span>
                      </td>
                      <td className="px-3 py-3">
                        <div className="flex items-center gap-2">
                          <span className="font-mono text-xs text-foreground/90 min-w-[64px]">{s.sent_today} / {s.effective_limit}</span>
                          <div className="h-1 w-20 overflow-hidden rounded-full bg-muted">
                            <div className={`h-full ${s.status === "error" ? "bg-red-500" : "bg-cyan-500"} transition-all`} style={{ width: `${used}%` }} />
                          </div>
                        </div>
                      </td>
                      <td className="px-3 py-3" data-testid={`sender-health-cell-${s.id}`}>
                        <div className="flex items-center gap-2">
                          <span className={`font-mono text-sm font-semibold ${t.color}`} data-testid={`sender-health-score-${s.id}`}>{s.sending_health}</span>
                          <div className="h-1 w-16 overflow-hidden rounded-full bg-muted">
                            <div className={`h-full ${t.dot} transition-all`} style={{ width: `${s.sending_health}%` }} />
                          </div>
                          <span className="text-[10px] uppercase text-muted-foreground">{t.label}</span>
                        </div>
                        {s.sent_14d > 0 && (
                          <p className="mt-0.5 font-mono text-[10px] text-muted-foreground">
                            {s.sent_14d} sent · {s.bounce_rate_14d}% bounce · {s.reply_rate_14d}% reply (14d)
                          </p>
                        )}
                      </td>
                      <td className="px-3 py-3">
                        <div className="flex flex-wrap gap-1">
                          <Pill cls={SENDER_STATUS[s.status].cls} testId={`sender-status-${s.id}`}>{SENDER_STATUS[s.status].label}</Pill>
                          {s.guardrail_status === "resting" && <Pill cls="border-amber-500/30 bg-amber-500/10 text-amber-300" testId={`sender-guardrail-${s.id}`}>Resting{s.guardrail_rest_until ? ` until ${new Date(s.guardrail_rest_until).toLocaleDateString()}` : ""}</Pill>}
                          {s.guardrail_status === "ramping" && <Pill cls="border-sky-500/30 bg-sky-500/10 text-sky-300" testId={`sender-guardrail-${s.id}`}>Ramping back</Pill>}
                          {s.guardrail_enabled === false && <Pill cls="border-border bg-muted text-muted-foreground" testId={`sender-guardrail-off-${s.id}`}>Guardrail off</Pill>}
                        </div>
                        {s.guardrail_reason && s.guardrail_status !== "ok" && <p className="mt-1 max-w-[220px] text-[11px] text-amber-300" data-testid={`sender-guardrail-reason-${s.id}`}>{s.guardrail_reason}</p>}
                        {s.last_error && <p className="mt-1 max-w-[180px] truncate text-[11px] text-red-300" data-testid={`sender-error-${s.id}`}>{s.last_error}</p>}
                      </td>
                      <td className="px-3 py-3 font-mono text-xs text-emerald-300">{fmt(s.reply_count)}</td>
                      <td className="px-3 py-3 font-mono text-xs text-foreground/75">{s.imap_host ? timeAgo(s.last_synced_at) : <span className="text-muted-foreground/60">off</span>}{(s.imap_auth_failures ?? 0) > 0 && <span className="block text-[10px] text-amber-300" data-testid={`sender-imap-backoff-${s.id}`}>{s.imap_auth_failures} auth failures{s.imap_next_retry_at ? ` · retry ${new Date(s.imap_next_retry_at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}` : ""}</span>}</td>
                      <td className="px-3 py-3 text-right">
                        <DropdownMenu>
                          <DropdownMenuTrigger render={<Button variant="ghost" size="icon-xs" data-testid={`sender-menu-${s.id}`} />}>
                            <MoreHorizontal className="size-4" />
                          </DropdownMenuTrigger>
                          <DropdownMenuContent align="end">
                            {s.auth_type === "google_oauth" && (
                              <DropdownMenuItem
                                onClick={() => { window.location.assign("/api/senders/google/oauth/start"); }}
                                data-testid={`sender-reconnect-google-${s.id}`}
                              >
                                <Plug className="size-4" />Reconnect Google
                              </DropdownMenuItem>
                            )}
                            <DropdownMenuItem onClick={() => test.mutate(s.id)} data-testid={`sender-test-${s.id}`}><Plug className="size-4" />Test connection</DropdownMenuItem>
                            <DropdownMenuItem onClick={() => setEditing(s)} data-testid={`sender-edit-limits-${s.id}`}><SlidersHorizontal className="size-4" />Inbox settings</DropdownMenuItem>
                            {s.status !== "demo" && (s.status === "paused" ? (
                              <DropdownMenuItem onClick={() => patch.mutate({ id: s.id, body: { status: "active" } })} data-testid={`sender-resume-${s.id}`}><Play className="size-4" />Resume sending</DropdownMenuItem>
                            ) : (
                              <DropdownMenuItem onClick={() => patch.mutate({ id: s.id, body: { status: "paused" } })} data-testid={`sender-pause-${s.id}`}><Pause className="size-4" />Pause sending</DropdownMenuItem>
                            ))}
                            {(s.guardrail_status === "resting" || s.guardrail_status === "ramping") && (
                              <DropdownMenuItem onClick={() => resumeGuardrail.mutate(s.id)} data-testid={`sender-guardrail-resume-${s.id}`}><Play className="size-4" />Resume from rest now</DropdownMenuItem>
                            )}
                            <DropdownMenuItem onClick={() => patch.mutate({ id: s.id, body: { guardrail_enabled: s.guardrail_enabled === false } })} data-testid={`sender-guardrail-toggle-${s.id}`}>
                              <Activity className="size-4" />{s.guardrail_enabled === false ? "Turn guardrail on" : "Turn guardrail off"}
                            </DropdownMenuItem>
                            <DropdownMenuSeparator />
                            <DropdownMenuItem variant="destructive" onClick={() => del.mutate(s.id)} data-testid={`sender-delete-${s.id}`}><Trash2 className="size-4" />Remove</DropdownMenuItem>
                          </DropdownMenuContent>
                        </DropdownMenu>
                        {testRes?.id === s.id && <div className="mt-2 w-[220px] text-left"><TestResult r={testRes.r} authType={s.auth_type} /></div>}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
      <div className="mt-8 grid gap-4 lg:grid-cols-3" data-testid="deliverability-guide">
        <div className="rounded-xl border border-border bg-panel p-6 lg:col-span-2">
          <p className="text-xs font-medium text-primary">Deliverability checklist</p>
          <h2 className="mt-1 font-heading text-lg font-semibold text-foreground">Before you send from a new domain</h2>
          <ul className="mt-4 grid gap-3 sm:grid-cols-2">
            {[
              ["SPF record", "Authorize your mail provider: v=spf1 include:_spf.google.com ~all"],
              ["DKIM signing", "Enable DKIM in Google Workspace / Microsoft 365 and publish the TXT key."],
              ["DMARC policy", "Start with v=DMARC1; p=none; rua=mailto:dmarc@yourdomain.com"],
              ["Custom tracking domain", "Point a subdomain (e.g. track.yourdomain.com) at this app for opens & clicks."],
              ["Sending health", "Watch each inbox's score here — above 85 is excellent, below 65 means something's off."],
              ["Separate sending domain", "Use lookalike domains (getbrand.com) so your main domain stays clean."],
            ].map(([t, b]) => (
              <li key={t} className="flex gap-3 rounded-lg border border-border bg-background p-3">
                <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-emerald-300" />
                <div><p className="text-sm font-medium text-foreground">{t}</p><p className="mt-0.5 font-mono text-[11px] leading-relaxed text-muted-foreground">{b}</p></div>
              </li>
            ))}
          </ul>
        </div>
        <div className="rounded-xl border border-border bg-gradient-to-b from-primary/[0.07] to-panel p-6">
          <p className="text-xs font-medium text-primary">Recommended limits</p>
          <h2 className="mt-1 font-heading text-lg font-semibold text-foreground">Healthy sending volume</h2>
          <div className="mt-4 space-y-3 text-sm">
            {[["Daily cap per inbox", "30–50 / day"], ["Gap between sends", "8–15 min"], ["Inboxes per domain", "2–3 max"], ["Bounce rate", "under 2%"], ["Reply rate target", "5%+"]].map(([a, b]) => (
              <div key={a} className="flex items-center justify-between border-b border-border/60 pb-2 last:border-0"><span className="text-muted-foreground">{a}</span><span className="font-mono text-foreground">{b}</span></div>
            ))}
          </div>
        </div>
      </div>
      <Dialog open={bulkEditOpen} onOpenChange={setBulkEditOpen}>
        <DialogContent className="sm:max-w-md" data-testid="bulk-edit-senders-dialog">
          <DialogHeader>
            <DialogTitle>Edit sender limits in bulk</DialogTitle>
            <DialogDescription>Set the same daily sending limit for {selectedIds.length} selected inboxes. Other inbox settings will remain unchanged.</DialogDescription>
          </DialogHeader>
          <div className="py-4 space-y-2">
            <Label>Daily sending limit per inbox</Label>
            <Input type="number" min={1} max={2000} value={bulkDailyLimit} onChange={(e) => setBulkDailyLimit(Math.min(2000, Math.max(1, Number(e.target.value) || 1)))} data-testid="bulk-sender-daily-limit-input" />
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setBulkEditOpen(false)}>Cancel</Button>
            <Button onClick={() => bulkSave.mutate()} disabled={bulkSave.isPending || selectedIds.length === 0} data-testid="bulk-sender-save">{bulkSave.isPending && <Loader2 className="size-4 animate-spin" />}Apply to {selectedIds.length} inboxes</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <BulkImportDialog open={bulkImportOpen} onOpenChange={setBulkImportOpen} onImported={inv} />
      <AddSenderDialog open={open} onOpenChange={setOpen} />
      <EditLimitsDialog sender={editing} onClose={() => setEditing(null)} />
    </AppShell>
  );
}
