import { useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Ban, BadgeCheck, Building2, CalendarCheck, CircleDot, Clock3, Inbox, Loader2, Mail, MailOpen, RefreshCw, Search, Send, UserX } from "lucide-react";
import { toast } from "sonner";
import { apiGet, apiPatch, apiPost } from "@/lib/api";
import type { InboxCounts, Sender, SyncResult, Thread, ThreadDetail, ThreadLabel, ThreadMessage } from "@/lib/types";
import { THREAD_LABEL, errMsg, timeAgo } from "@/lib/format";
import AppShell from "@/components/AppShell";
import { Pill } from "@/components/ui-kit";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { cn } from "@/lib/utils";

const FOLDERS: { key: keyof InboxCounts; label: string; dot?: string }[] = [
  { key: "all", label: "All replies" },
  { key: "unread", label: "Unread", dot: "bg-blue-500" },
  { key: "interested", label: "Interested", dot: "bg-emerald-400" },
  { key: "meeting_booked", label: "Meeting booked", dot: "bg-indigo-400" },
  { key: "not_interested", label: "Not interested", dot: "bg-red-400" },
  { key: "out_of_office", label: "Out of office", dot: "bg-orange-400" },
  { key: "wrong_person", label: "Wrong person", dot: "bg-slate-400" },
];

function Message({ m }: { m: ThreadMessage }) {
  const out = m.direction === "out";
  return (
    <div className={cn("flex", out ? "justify-end" : "justify-start")} data-testid={`thread-message-${m.id}`}>
      <div className={cn("max-w-[88%] rounded-xl border px-4 py-3", out ? "border-blue-500/25 bg-blue-600/10" : "border-border bg-muted")}>
        <div className="mb-1.5 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
          <span className="font-mono text-foreground/75">{m.from_email}</span>
          {m.kind === "campaign" && <Pill cls="border-border bg-secondary text-muted-foreground">Campaign email</Pill>}
          {m.kind === "manual" && <Pill cls="border-blue-500/30 bg-blue-500/10 text-blue-300">Your reply</Pill>}
          {m.kind === "manual" && m.opened_at && <Pill cls="border-emerald-500/30 bg-emerald-500/10 text-emerald-300">Opened · {m.open_count ?? 1}</Pill>}
          {m.kind === "manual" && !m.opened_at && m.tracking_enabled && <Pill cls="border-border bg-secondary text-muted-foreground">Tracking · no open yet</Pill>}
          {m.kind === "manual" && !m.tracking_enabled && <Pill cls="border-border bg-secondary text-muted-foreground">Open tracking off</Pill>}
          <span>· {new Date(m.at).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}</span>
        </div>
        <p className="mb-1 text-xs font-medium text-muted-foreground">{m.subject}</p>
        <p className="whitespace-pre-wrap text-sm leading-relaxed text-foreground/90">{m.body}</p>
      </div>
    </div>
  );
}

export default function MasterInbox() {
  const [foldersExpanded, setFoldersExpanded] = useState(false);
  const [replyBoxHeight, setReplyBoxHeight] = useState(112);
  const resizeStart = useRef<{ y: number; height: number } | null>(null);
  const qc = useQueryClient();
  const [params, setParams] = useSearchParams();
  const selected = params.get("t");
  const [folder, setFolder] = useState<keyof InboxCounts>("all");
  const [q, setQ] = useState("");
  const [reply, setReply] = useState("");
  const [trackReplyOpens, setTrackReplyOpens] = useState(false);
  const [composeOpen, setComposeOpen] = useState(false);
  const [composeTo, setComposeTo] = useState("");
  const [composeSubject, setComposeSubject] = useState("");
  const [composeBody, setComposeBody] = useState("");
  const [composeSender, setComposeSender] = useState("");
  const [composeTrack, setComposeTrack] = useState(false);
  const senders = useQuery({ queryKey: ["senders"], queryFn: () => apiGet<Sender[]>("/senders") });
  const counts = useQuery({ queryKey: ["inbox-counts"], queryFn: () => apiGet<InboxCounts>("/inbox/counts") });
  const threads = useQuery({
    queryKey: ["threads", folder, q],
    queryFn: () => apiGet<Thread[]>(`/inbox/threads?label=${folder}&q=${encodeURIComponent(q)}`),
    refetchInterval: 120000,
    refetchIntervalInBackground: false,
  });
  const detail = useQuery({
    queryKey: ["thread", selected],
    queryFn: () => apiGet<ThreadDetail>(`/inbox/threads/${selected}`),
    enabled: !!selected,
  });
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["threads"] });
    qc.invalidateQueries({ queryKey: ["inbox-counts"] });
  };
  const select = (id: string) => {
    setParams({ t: id });
    setReply("");
    setTimeout(invalidate, 400);
  };
  const label = useMutation({
    mutationFn: (l: ThreadLabel) => apiPatch<Thread>(`/inbox/threads/${selected}`, { label: l }),
    onSuccess: () => { invalidate(); qc.invalidateQueries({ queryKey: ["thread", selected] }); toast.success("Label updated"); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const markUnread = useMutation({
    mutationFn: () => apiPatch<Thread>(`/inbox/threads/${selected}`, { unread: true }),
    onSuccess: () => { invalidate(); setParams({}); },
  });
  const send = useMutation({
    mutationFn: () => apiPost<ThreadMessage>(`/inbox/threads/${selected}/reply`, { body: reply, track_opens: trackReplyOpens }),
    onSuccess: () => { setReply(""); qc.invalidateQueries({ queryKey: ["thread", selected] }); invalidate(); toast.success("Reply sent"); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const compose = useMutation({
    mutationFn: () => apiPost<Thread>("/inbox/compose", { sender_id: composeSender, to_email: composeTo, subject: composeSubject, body: composeBody, track_opens: composeTrack }),
    onSuccess: (t) => { setComposeOpen(false); setComposeTo(""); setComposeSubject(""); setComposeBody(""); setComposeTrack(false); invalidate(); select(t.id); toast.success("Email sent and added to Master Inbox"); },
    onError: (e) => toast.error(errMsg(e)),
  });
  const sync = useMutation({
    mutationFn: () => apiPost<SyncResult>("/inbox/sync"),
    onSuccess: (r) => {
      invalidate();
      if (r.errors.length) toast.error(`Sync issues: ${r.errors[0]}`);
      else toast.success(r.new_replies ? `${r.new_replies} new replies` : "Inbox is up to date");
    },
    onError: (e) => toast.error(errMsg(e)),
  });
  const list = threads.isError ? [] : threads.data ?? [];
  const d = detail.isError ? undefined : detail.data;
  const crmContext = useQuery({
    queryKey: ["crm", "inbox-context", selected],
    queryFn: () => apiGet<{ contact: { id: string } | null; deals: { id: string }[]; tasks: { id: string }[] }>("/crm/inbox/" + selected + "/context"),
    enabled: !!selected,
  });
  const addToCRM = useMutation({
    mutationFn: () => apiPost("/crm/contacts", { name: d?.thread.contact_name || d?.thread.contact_email, email: d?.thread.contact_email, company_name: d?.thread.company || "", source: "master_inbox", source_thread_id: selected }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["crm"] }); toast.success("Contact added to CRM"); },
    onError: (e) => toast.error(errMsg(e)),
  });

  return (
    <AppShell wide>
      <div className="mb-5 flex items-end justify-between gap-4 animate-fade-up">
        <div>
          <h1 className="font-heading text-2xl font-bold text-foreground sm:text-[28px]" data-testid="page-title">Master Inbox</h1>
          <p className="mt-1 text-sm text-muted-foreground">Every reply from every sender account, in one place.</p>
        </div>
        <div className="flex items-center gap-2">
        <Button onClick={() => { setComposeSender(senders.data?.find(s => s.status === "active")?.id ?? ""); setComposeOpen(true); }} data-testid="inbox-compose-button"><Mail className="size-4" /> New Email</Button>
        <Button variant="outline" onClick={() => sync.mutate()} disabled={sync.isPending} data-testid="inbox-sync-button">
          <RefreshCw className={cn("size-4", sync.isPending && "animate-spin")} /> Sync inboxes
        </Button>
        </div>
      </div>

      {composeOpen && <div className="fixed inset-0 z-[100] flex items-center justify-center bg-black/60 p-4" role="dialog" aria-modal="true" aria-label="Compose new email">
        <form onSubmit={(e) => { e.preventDefault(); if (composeTo.trim() && composeSubject.trim() && composeBody.trim() && composeSender) compose.mutate(); }} className="w-full max-w-xl space-y-3 rounded-xl border border-border bg-panel p-5 shadow-2xl">
          <div className="flex items-center justify-between"><h2 className="text-lg font-semibold">New Email</h2><Button type="button" variant="ghost" size="sm" onClick={() => setComposeOpen(false)}>Close</Button></div>
          <label className="block space-y-1 text-xs text-muted-foreground">From
            <Select value={composeSender} onValueChange={setComposeSender}><SelectTrigger className="w-full"><SelectValue placeholder="Choose sender inbox">{(v) => senders.data?.find(s => s.id === v)?.email}</SelectValue></SelectTrigger><SelectContent>{(senders.data ?? []).filter(s => s.status === "active").map(s => <SelectItem key={s.id} value={s.id}>{s.email}</SelectItem>)}</SelectContent></Select>
          </label>
          <label className="block space-y-1 text-xs text-muted-foreground">To<Input type="email" required value={composeTo} onChange={e => setComposeTo(e.target.value)} placeholder="recipient@example.com" /></label>
          <label className="block space-y-1 text-xs text-muted-foreground">Subject<Input required value={composeSubject} onChange={e => setComposeSubject(e.target.value)} placeholder="Email subject" /></label>
          <label className="block space-y-1 text-xs text-muted-foreground">Message<Textarea required value={composeBody} onChange={e => setComposeBody(e.target.value)} rows={8} placeholder="Write your email..." /></label>
          <label className="flex items-center gap-2 text-xs text-muted-foreground"><input type="checkbox" checked={composeTrack} onChange={e => setComposeTrack(e.target.checked)} className="accent-blue-500" /> Track email opens</label>
          <div className="flex justify-end gap-2"><Button type="button" variant="outline" onClick={() => setComposeOpen(false)}>Cancel</Button><Button type="submit" disabled={compose.isPending || !composeSender || !composeTo.trim() || !composeSubject.trim() || !composeBody.trim()}>{compose.isPending ? <Loader2 className="size-4 animate-spin" /> : <Send className="size-4" />} Send email</Button></div>
        </form>
      </div>}

      <div className={cn("relative grid h-[calc(100vh-11.5rem)] min-h-[520px] overflow-hidden rounded-xl border border-border bg-panel md:grid-cols-[320px_1fr]", foldersExpanded ? "lg:grid-cols-[220px_360px_1fr]" : "lg:grid-cols-[56px_360px_1fr]")}>
        <aside className="relative z-30 hidden h-full w-full overflow-hidden border-r border-border bg-panel py-3 transition-colors duration-200 lg:block" onMouseEnter={() => setFoldersExpanded(true)} onMouseLeave={() => setFoldersExpanded(false)} data-testid="inbox-folders">
          {FOLDERS.map((f) => (
            <button
              key={f.key}
              onClick={() => setFolder(f.key)}
              data-testid={`inbox-folder-${f.key}`}
              className={cn(
                "mx-1 flex h-9 w-[210px] items-center gap-2 rounded-md px-2.5 py-1.5 text-xs transition-colors duration-150",
                folder === f.key ? "bg-secondary text-foreground" : "text-muted-foreground hover:bg-foreground/[0.03] hover:text-foreground/90",
              )}
            >
              {f.key === "all" ? <Inbox className="size-4 shrink-0" /> : f.key === "unread" ? <CircleDot className="size-4 shrink-0 text-blue-500" /> : f.key === "interested" ? <BadgeCheck className="size-4 shrink-0 text-emerald-400" /> : f.key === "meeting_booked" ? <CalendarCheck className="size-4 shrink-0 text-indigo-400" /> : f.key === "not_interested" ? <Ban className="size-4 shrink-0 text-rose-400" /> : f.key === "out_of_office" ? <Clock3 className="size-4 shrink-0 text-orange-400" /> : <UserX className="size-4 shrink-0 text-slate-400" />}
              <span className={cn("flex-1 whitespace-nowrap text-left transition-opacity duration-150", foldersExpanded ? "opacity-100" : "opacity-0")}>{f.label}</span>
              <span className={cn("font-mono text-[11px] text-muted-foreground transition-opacity duration-150", foldersExpanded ? "opacity-100" : "opacity-0")} data-testid={`inbox-folder-count-${f.key}`}>{counts.data?.[f.key] ?? 0}</span>
            </button>
          ))}
        </aside>

        <div className={cn("flex min-h-0 min-w-0 flex-col border-r border-border lg:col-start-2", selected && "hidden md:flex")}>
          <div className="space-y-2 border-b border-border p-3">
            <div className="relative">
              <Search className="absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
              <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search replies" className="h-9 pl-9" data-testid="inbox-search-input" />
            </div>
            <div className="lg:hidden">
              <Select value={folder} onValueChange={(v: string) => setFolder(v as keyof InboxCounts)}>
                <SelectTrigger size="sm" className="w-full" data-testid="inbox-folder-select"><SelectValue>{(v) => FOLDERS.find((f) => f.key === v)?.label}</SelectValue></SelectTrigger>
                <SelectContent>{FOLDERS.map((f) => <SelectItem key={f.key} value={f.key}>{f.label}</SelectItem>)}</SelectContent>
              </Select>
            </div>
          </div>
          <ul className="min-h-0 flex-1 overflow-y-auto scroll-thin" data-testid="inbox-thread-list">
            {list.map((t) => (
              <li key={t.id}>
                <button
                  onClick={() => select(t.id)}
                  data-testid={`inbox-thread-${t.id}`}
                  className={cn(
                    "relative w-full border-b border-border/70 px-4 py-3 text-left transition-colors duration-150",
                    selected === t.id ? "bg-secondary" : "hover:bg-foreground/[0.025]",
                  )}
                >
                  {t.unread && <span className="absolute left-1.5 top-[18px] size-1.5 rounded-full bg-blue-500" />}
                  <div className="flex items-center justify-between gap-2">
                    <p className={cn("truncate text-sm", t.unread ? "font-semibold text-foreground" : "text-foreground/90")}>{t.contact_name}</p>
                    <span className="shrink-0 font-mono text-[11px] text-muted-foreground">{timeAgo(t.last_at)}</span>
                  </div>
                  <p className="truncate text-xs text-muted-foreground">{t.subject}</p>
                  <p className="mt-0.5 line-clamp-2 text-xs text-muted-foreground">{t.snippet}</p>
                  <div className="mt-2 flex items-center gap-2">
                    {t.label !== "none" && <Pill cls={THREAD_LABEL[t.label].cls}>{THREAD_LABEL[t.label].label}</Pill>}
                    <span className="truncate text-[11px] text-muted-foreground/70">{t.campaign_name}</span>
                  </div>
                </button>
              </li>
            ))}
            {threads.data && list.length === 0 && (
              <li className="flex flex-col items-center px-6 py-16 text-center text-sm text-muted-foreground" data-testid="inbox-empty">
                <Inbox className="mb-3 size-6" />No conversations here yet.
              </li>
            )}
          </ul>
        </div>

        <section className={cn("flex min-h-0 min-w-0 flex-col lg:col-start-3", !selected && "hidden md:flex")} data-testid="inbox-thread-view">
          {!selected || !d ? (
            <div className="flex flex-1 flex-col items-center justify-center text-center text-sm text-muted-foreground">
              {detail.isLoading ? <Loader2 className="size-5 animate-spin" /> : <><Mail className="mb-3 size-7 text-muted-foreground/70" />Select a conversation to read and reply.</>}
            </div>
          ) : (
            <>
              <div className="flex flex-wrap items-center gap-3 border-b border-border px-5 py-3.5">
                <Button variant="ghost" size="icon-sm" className="md:hidden" onClick={() => setParams({})} data-testid="inbox-back-button"><ArrowLeft className="size-4" /></Button>
                <div className="grid size-9 place-items-center rounded-full bg-gradient-to-br from-blue-600 to-cyan-500 text-sm font-bold text-white">{d.thread.contact_name[0]?.toUpperCase()}</div>
                <div className="min-w-0 flex-1">
                  <p className="truncate font-medium text-foreground" data-testid="thread-contact-name">{d.thread.contact_name}</p>
                  <p className="flex items-center gap-2 truncate text-xs text-muted-foreground">
                    <span className="font-mono">{d.thread.contact_email}</span>
                    {d.thread.company && <span className="flex items-center gap-1"><Building2 className="size-3" />{d.thread.company}</span>}
                  </p>
                </div>
                <Select value={d.thread.label} onValueChange={(v: string) => { if (v && v !== d.thread.label) label.mutate(v as ThreadLabel); }}>
                  <SelectTrigger size="sm" className="w-44" data-testid="thread-label-select"><SelectValue>{(v) => THREAD_LABEL[v as ThreadLabel]?.label}</SelectValue></SelectTrigger>
                  <SelectContent>{Object.entries(THREAD_LABEL).map(([k, v]) => <SelectItem key={k} value={k} data-testid={`thread-label-option-${k}`}>{v.label}</SelectItem>)}</SelectContent>
                </Select>
                <Button variant="ghost" size="icon-sm" onClick={() => markUnread.mutate()} title="Mark unread" data-testid="thread-mark-unread-button"><MailOpen className="size-4" /></Button>
              </div>
              <div className="border-b border-border px-5 py-2 text-xs text-muted-foreground">
                Campaign <span className="text-foreground/75">{d.thread.campaign_name}</span> · via <span className="font-mono text-foreground/75">{d.thread.sender_email}</span>
              </div>
              <div className="flex items-center justify-between gap-3 border-b border-border bg-muted/20 px-5 py-2.5" data-testid="inbox-crm-context">
                <div className="text-xs"><span className="font-semibold text-foreground">CRM</span><span className="ml-2 text-muted-foreground">{crmContext.data?.contact ? "Contact linked · " + crmContext.data.deals.length + " opportunities · " + crmContext.data.tasks.length + " tasks" : "Not yet in your CRM"}</span></div>
                {crmContext.data?.contact ? <a href="/crm" className="text-xs font-medium text-primary hover:underline">Open CRM</a> : <Button size="xs" variant="outline" onClick={() => addToCRM.mutate()} disabled={addToCRM.isPending || crmContext.isLoading}>Add contact to CRM</Button>}
              </div>
              <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-5 scroll-thin" data-testid="thread-messages">
                {d.messages.map((m) => <Message key={m.id} m={m} />)}
              </div>
              {d.thread.suggested_reply && (
                <div className="border-t border-emerald-500/25 bg-emerald-500/[0.05] px-5 py-3" data-testid="suggested-reply-draft">
                  <div className="flex items-center justify-between gap-3">
                    <p className="text-xs font-semibold text-emerald-300">Suggested reply — review before sending</p>
                    <Button type="button" size="xs" variant="outline" onClick={() => setReply(d.thread.suggested_reply ?? "")} data-testid="suggested-reply-use">Use draft</Button>
                  </div>
                  <p className="mt-1.5 whitespace-pre-wrap text-sm text-foreground/85">{d.thread.suggested_reply}</p>
                </div>
              )}
              <form
                onSubmit={(e) => { e.preventDefault(); if (reply.trim()) send.mutate(); }}
                className="sticky bottom-0 z-10 flex-none border-t border-border bg-panel p-4"
              >
                <div className="relative pt-4">
                  <div
                    role="separator"
                    aria-orientation="horizontal"
                    aria-label="Resize reply box"
                    title="Drag this handle upward to expand or downward to shrink"
                    className="absolute left-0 top-0 z-30 flex h-3 w-12 -translate-y-1/2 touch-none cursor-ns-resize select-none items-center justify-center rounded-full border border-primary/40 bg-background/95 px-1.5 shadow-sm hover:bg-accent"
                    onPointerDown={(e) => {
                      e.preventDefault();
                      e.currentTarget.setPointerCapture(e.pointerId);
                      resizeStart.current = { y: e.clientY, height: replyBoxHeight };
                    }}
                    onPointerMove={(e) => {
                      if (!resizeStart.current) return;
                      e.preventDefault();
                      const delta = resizeStart.current.y - e.clientY;
                      setReplyBoxHeight(Math.max(80, Math.min(600, resizeStart.current.height + delta)));
                    }}
                    onPointerUp={(e) => {
                      if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId);
                      resizeStart.current = null;
                    }}
                    onLostPointerCapture={() => { resizeStart.current = null; }}
                  >
                    <span className="h-0.5 w-7 rounded-full bg-primary" />
                  </div>
                  <Textarea
                    value={reply}
                    onChange={(e) => setReply(e.target.value)}
                    onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && reply.trim()) send.mutate(); }}
                    rows={4}
                    placeholder={`Reply to ${d.thread.contact_name.split(" ")[0]}…`}
                    style={{ height: replyBoxHeight }}
                    className="min-h-0 max-h-none resize-none overflow-y-auto bg-background field-sizing-fixed"
                    data-testid="reply-textarea"
                  />
                </div>
                <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-col gap-1">
                    <span className="text-[11px] text-muted-foreground/70">Ctrl/⌘ + Enter to send · sends from {d.thread.sender_email}</span>
                    <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
                      <input type="checkbox" checked={trackReplyOpens} onChange={(e) => setTrackReplyOpens(e.target.checked)} className="accent-blue-500" data-testid="reply-open-tracking-toggle" />
                      Track email opens (optional)
                    </label>
                  </div>
                  <Button type="submit" size="sm" disabled={!reply.trim() || send.isPending} data-testid="reply-send-button">
                    {send.isPending ? <Loader2 className="size-4 animate-spin" /> : <Send className="size-4" />} Send reply
                  </Button>
                </div>
              </form>
            </>
          )}
        </section>
      </div>
    </AppShell>
  );
}
