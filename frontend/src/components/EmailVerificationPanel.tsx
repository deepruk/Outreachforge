import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, FileCheck2, Trash2, Upload } from "lucide-react";
import { apiDelete } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Panel } from "@/components/ui-kit";

type VerificationResult = { email: string; status: "safe" | "invalid" | "risky" | "unknown" };

type VerificationJob = {
  id: string;
  filename: string;
  status: "queued" | "running" | "completed" | "failed";
  total: number;
  processed: number;
  summary?: Record<string, number>;
  error?: string;
  file_retained: boolean;
  created_at: string;
};

async function loadJobs(): Promise<VerificationJob[]> {
  const response = await fetch("/api/crm/email-verification/jobs", { credentials: "include" });
  if (!response.ok) throw new Error("Could not load verification jobs.");
  return response.json();
}

export default function EmailVerificationPanel() {
  const inputRef = useRef<HTMLInputElement>(null);
  const [feedback, setFeedback] = useState("");
  const [singleEmail, setSingleEmail] = useState("");
  const [singleResult, setSingleResult] = useState<VerificationResult | null>(null);
  const qc = useQueryClient();

  const checkOne = useMutation({
    mutationFn: async (email: string): Promise<VerificationResult> => {
      const response = await fetch("/api/crm/email-verification/check", {
        method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email }),
      });
      if (!response.ok) {
        const error = await response.json().catch(() => null);
        throw new Error(error?.detail || "Could not verify this email.");
      }
      return response.json();
    },
    onSuccess: (result) => {
      setSingleResult(result);
      qc.invalidateQueries({ queryKey: ["crm", "leads"] });
    },
    onError: (error) => setFeedback(error instanceof Error ? error.message : "Could not verify this email."),
  });
  const jobs = useQuery({
    queryKey: ["crm", "email-verification", "jobs"],
    queryFn: loadJobs,
    refetchInterval: (query) => (query.state.data ?? []).some((job) => job.status === "queued" || job.status === "running") ? 2500 : 15000,
  });

  const upload = useMutation({
    mutationFn: async (file: File) => {
      const body = new FormData();
      body.append("file", file);
      const response = await fetch("/api/crm/email-verification/jobs", {
        method: "POST", credentials: "include", body,
      });
      if (!response.ok) {
        const error = await response.json().catch(() => null);
        throw new Error(error?.detail || "Upload failed.");
      }
      return response.json();
    },
    onSuccess: () => {
      setFeedback("CSV uploaded. Verification has been queued.");
      qc.invalidateQueries({ queryKey: ["crm", "email-verification", "jobs"] });
      qc.invalidateQueries({ queryKey: ["crm", "leads"] });
      if (inputRef.current) inputRef.current.value = "";
    },
    onError: (error) => setFeedback(error instanceof Error ? error.message : "Upload failed."),
  });

  const deleteFile = useMutation({
    mutationFn: (jobId: string) => apiDelete<void>(`/crm/email-verification/jobs/${jobId}/file`),
    onSuccess: () => {
      setFeedback("Uploaded CSV permanently deleted. Verification results and CRM leads were kept.");
      qc.invalidateQueries({ queryKey: ["crm", "email-verification", "jobs"] });
    },
    onError: () => setFeedback("Could not delete the uploaded CSV. Please try again."),
  });

  async function download(job: VerificationJob) {
    const response = await fetch(`/api/crm/email-verification/jobs/${job.id}/export`, { credentials: "include" });
    if (!response.ok) { setFeedback("Could not download verification results."); return; }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `email-verification-${job.id}.csv`;
    anchor.click();
    URL.revokeObjectURL(url);
  }

  return <Panel title="Rohence Verify" testId="crm-email-verification">
    <div className="space-y-3 p-4">
      <div className="flex flex-wrap items-end gap-2 rounded-md border border-border p-3">
        <div className="min-w-0 flex-1">
          <label htmlFor="rohence-single-email" className="mb-1 block text-xs font-medium">Verify one email</label>
          <input id="rohence-single-email" type="email" value={singleEmail} onChange={(event) => setSingleEmail(event.target.value)} placeholder="name@company.com" className="h-9 w-full rounded-md border border-input bg-background px-3 text-sm" />
        </div>
        <Button size="sm" variant="outline" disabled={!singleEmail.trim() || checkOne.isPending} onClick={() => { setSingleResult(null); checkOne.mutate(singleEmail.trim()); }}>
          {checkOne.isPending ? "Checking…" : "Verify email"}
        </Button>
        {singleResult && <p className="w-full text-xs text-muted-foreground">{singleResult.email}: <span className="font-semibold capitalize">{singleResult.status}</span></p>}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="max-w-2xl">
          <p className="text-sm font-medium">Verify up to 25,000 unique email addresses per CSV</p>
          <p className="mt-1 text-xs text-muted-foreground">Upload a CSV with an Email column. Rohence Verify uses DNS and SMTP checks (no email is sent). Results sync to matching CRM leads; checks run only when you upload a file.</p>
        </div>
        <input ref={inputRef} type="file" accept=".csv,text/csv" className="hidden" onChange={(event) => {
          const file = event.target.files?.[0];
          if (file) upload.mutate(file);
        }} />
        <Button size="sm" onClick={() => inputRef.current?.click()} disabled={upload.isPending}>
          <Upload className="mr-2 size-4" />{upload.isPending ? "Uploading…" : "Upload CSV"}
        </Button>
      </div>
      {feedback && <p role="status" className="rounded-md border border-border bg-muted/30 px-3 py-2 text-xs">{feedback}</p>}
      {jobs.isLoading ? <p className="text-sm text-muted-foreground">Loading verification history…</p> : null}
      {jobs.error ? <p role="alert" className="text-sm text-destructive">Could not load verification history.</p> : null}
      <div className="divide-y divide-border rounded-md border border-border">
        {(jobs.data ?? []).map((job) => {
          const progress = job.total ? Math.min(100, Math.round((job.processed / job.total) * 100)) : 0;
          return <div key={job.id} className="space-y-2 p-3">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0">
                <p className="truncate text-sm font-medium">{job.filename}</p>
                <p className="mt-1 text-xs text-muted-foreground">{job.processed.toLocaleString()} / {job.total.toLocaleString()} checked · {new Date(job.created_at).toLocaleString()}</p>
              </div>
              <span className="rounded-full bg-muted px-2 py-1 text-xs capitalize">{job.status}</span>
            </div>
            {(job.status === "running" || job.status === "queued") && <div className="h-2 overflow-hidden rounded-full bg-muted"><div className="h-full rounded-full bg-primary transition-all" style={{ width: `${progress}%` }} /></div>}
            {job.summary && <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
              <span>Valid: {job.summary.safe ?? 0}</span><span>Invalid: {job.summary.invalid ?? 0}</span><span>Risky: {job.summary.risky ?? 0}</span><span>Unknown: {job.summary.unknown ?? 0}</span>
            </div>}
            {job.error && <p role="alert" className="text-xs text-destructive">{job.error}</p>}
            <div className="flex flex-wrap gap-2">
              {job.status === "completed" && <Button size="sm" variant="outline" onClick={() => download(job)}><Download className="mr-1 size-3.5" />Download results</Button>}
              {job.file_retained && <Button size="sm" variant="ghost" className="text-destructive" disabled={deleteFile.isPending || job.status === "queued" || job.status === "running"} onClick={() => {
                if (window.confirm("Permanently delete only the uploaded CSV? Verification results and CRM leads will remain.")) deleteFile.mutate(job.id);
              }}><Trash2 className="mr-1 size-3.5" />Delete uploaded file</Button>}
              {!job.file_retained && <span className="inline-flex items-center gap-1 text-xs text-muted-foreground"><FileCheck2 className="size-3.5" />Uploaded file deleted; results retained</span>}
            </div>
          </div>;
        })}
        {!jobs.isLoading && !(jobs.data ?? []).length && <p className="p-4 text-sm text-muted-foreground">No verification jobs yet.</p>}
      </div>
    </div>
  </Panel>;
}
