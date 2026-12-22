"use client";

import { useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { ArrowLeft, Shield, Database, Lock, Eye, FileCheck, Globe, Cpu, Download, Trash2, CheckCircle2, AlertTriangle } from "lucide-react";
import { Footer } from "@/components/ui/Footer";
import { useAuth } from "@/hooks/useAuth";
import { exportMyData, deleteMyAccount } from "@/lib/api";

export default function PrivacyPolicyPage() {
  const lastUpdated = "December 22, 2026";
  const router = useRouter();
  const { user } = useAuth();
  const [exporting, setExporting] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [actionStatus, setActionStatus] = useState<{ type: "success" | "error"; text: string } | null>(null);

  const handleExport = async () => {
    setExporting(true);
    setActionStatus(null);
    try {
      const payload = await exportMyData();
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "asklytics-my-data.json";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      setActionStatus({ type: "success", text: "Your personal data export (profile, conversations, sessions, and uploads) was downloaded." });
    } catch (err: unknown) {
      setActionStatus({ type: "error", text: err instanceof Error ? err.message : "Failed to export account data." });
    } finally {
      setExporting(false);
    }
  };

  const handleDeleteAccount = async () => {
    setDeleting(true);
    setActionStatus(null);
    try {
      await deleteMyAccount();
      setActionStatus({ type: "success", text: "Your account and all associated sessions, conversations, and uploads have been permanently deleted." });
      setConfirmDelete(false);
      setTimeout(() => router.push("/"), 1200);
    } catch (err: unknown) {
      setActionStatus({ type: "error", text: err instanceof Error ? err.message : "Failed to delete account." });
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="min-h-screen bg-[#050810] text-slate-200 flex flex-col justify-between">
      {/* Header Navigation */}
      <nav className="border-b border-white/10 bg-[#050810]/80 backdrop-blur-md px-6 py-4 sticky top-0 z-20">
        <div className="max-w-5xl mx-auto flex items-center justify-between">
          <Link
            href="/"
            className="flex items-center gap-2 text-sm text-slate-400 hover:text-white transition-colors"
          >
            <ArrowLeft size={16} />
            Back to Home
          </Link>
          <div className="flex items-center gap-2">
            <Shield size={18} className="text-indigo-400" />
            <span className="text-white font-semibold text-sm">Asklytics Legal Hub</span>
          </div>
        </div>
      </nav>

      {/* Main Content */}
      <main className="max-w-4xl mx-auto px-6 py-14 flex-1">
        {/* Title */}
        <div className="mb-12">
          <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-indigo-500/10 border border-indigo-500/20 text-indigo-400 text-xs font-medium mb-4">
            <Shield size={12} />
            Data Protection & Transparency
          </div>
          <h1 className="text-4xl md:text-5xl font-extrabold text-white tracking-tight mb-4">
            Privacy Policy
          </h1>
          <p className="text-slate-400 text-sm">
            Last Updated: <span className="text-slate-300 font-medium">{lastUpdated}</span> • Effective Date: January 1, 2026
          </p>
        </div>

        {/* Overview Banner */}
        <div className="p-6 rounded-2xl bg-indigo-950/20 border border-indigo-500/30 mb-12">
          <h3 className="text-lg font-semibold text-white mb-2 flex items-center gap-2">
            <Eye size={18} className="text-indigo-400" />
            Our Core Privacy Commitment
          </h3>
          <p className="text-slate-300 text-sm leading-relaxed">
            Asklytics is built from the ground up for verifiable data intelligence. <strong>You retain 100% ownership of your datasets and queries.</strong> We do not sell, rent, or commercialize your business data or uploaded files to third parties, nor do we use your proprietary figures to train public foundation models.
          </p>
        </div>

        {/* Policy Sections */}
        <div className="space-y-12 text-sm leading-relaxed text-slate-300">
          {/* Section 1 */}
          <section className="space-y-4">
            <h2 className="text-xl font-bold text-white flex items-center gap-2.5 border-b border-white/10 pb-2">
              <Database size={18} className="text-indigo-400" />
              1. What User Data We Collect
            </h2>
            <p>
              When you interact with Asklytics, we collect and process only the minimum amount of data required to deliver reliable conversational analytics:
            </p>
            <ul className="list-disc pl-6 space-y-2 text-slate-300">
              <li>
                <strong className="text-white">Account Information:</strong> If you register an account, we collect your email address and a salted, cryptographically hashed representation of your password (via bcrypt). We never store plaintext passwords.
              </li>
              <li>
                <strong className="text-white">Uploaded Datasets & Files:</strong> When you upload a CSV or connect a tabular database, we store table schema metadata (column names, inferred data types, statistical ranges) and row records necessary to execute SQL queries within your isolated session database.
              </li>
              <li>
                <strong className="text-white">Conversational Prompts & SQL Queries:</strong> Natural language questions asked in the chat interface, the resulting SQL queries generated by the query planning engine, and the structured conversation state.
              </li>
              <li>
                <strong className="text-white">Technical & Usage Telemetry:</strong> Anonymized query execution latency (ms), rows scanned, error telemetry, IP addresses, user-agent strings, and session IDs to guarantee AST guardrails and server health.
              </li>
            </ul>
          </section>

          {/* Section 2 */}
          <section className="space-y-4">
            <h2 className="text-xl font-bold text-white flex items-center gap-2.5 border-b border-white/10 pb-2">
              <Cpu size={18} className="text-indigo-400" />
              2. How We Process Your Data & AI Integrations
            </h2>
            <p>
              Asklytics utilizes a multi-stage verification pipeline to prevent hallucinations and secure database interactions:
            </p>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4 my-4">
              <div className="p-4 rounded-xl bg-slate-900/60 border border-white/10">
                <h4 className="font-semibold text-white mb-1.5 flex items-center gap-1.5 text-xs uppercase tracking-wider text-indigo-400">
                  Dual-Model Query Planning
                </h4>
                <p className="text-xs text-slate-400">
                  Natural language prompts and table schema excerpts (column names and sample data ranges) are transmitted to Google Gemini and/or Groq APIs strictly to generate read-only SQL queries.
                </p>
              </div>
              <div className="p-4 rounded-xl bg-slate-900/60 border border-white/10">
                <h4 className="font-semibold text-white mb-1.5 flex items-center gap-1.5 text-xs uppercase tracking-wider text-emerald-400">
                  Deterministic Verification
                </h4>
                <p className="text-xs text-slate-400">
                  SQL queries run locally against your isolated SQLite/Postgres database. Stage 2 claims are recomputed deterministically in software against raw rows before display.
                </p>
              </div>
            </div>
            <p className="text-xs text-slate-400">
              *Note: Third-party LLM providers (Google AI Studio and Groq) process API requests pursuant to enterprise data handling commitments where API inputs are not used to train global commercial models.
            </p>
          </section>

          {/* Section 3 */}
          <section className="space-y-4">
            <h2 className="text-xl font-bold text-white flex items-center gap-2.5 border-b border-white/10 pb-2">
              <Globe size={18} className="text-indigo-400" />
              3. Third-Party Embeds & Services
            </h2>
            <p>
              To provide interactive visualizations, fonts, and media, the web application integrates select third-party services:
            </p>
            <ul className="list-disc pl-6 space-y-2 text-slate-300">
              <li>
                <strong className="text-white">Google Fonts & Typography:</strong> Font stylesheets and static assets are loaded securely from Google servers (`fonts.googleapis.com`, `fonts.gstatic.com`).
              </li>
              <li>
                <strong className="text-white">Image CDN & Stock Assets:</strong> Illustrated graphics and stock imagery are served via vetted public CDNs (`cdn.21st.dev`, `unsplash.com`). No personal user data or dataset contents are transmitted to these asset mirrors.
              </li>
              <li>
                <strong className="text-white">Cloud Authentication (Optional):</strong> If enabled by your organization, Supabase Auth handles managed session tokens and PostgreSQL Row Level Security.
              </li>
            </ul>
          </section>

          {/* Section 4 */}
          <section className="space-y-4">
            <h2 className="text-xl font-bold text-white flex items-center gap-2.5 border-b border-white/10 pb-2">
              <Lock size={18} className="text-indigo-400" />
              4. Security & AST Isolation Safeguards
            </h2>
            <p>
              We implement comprehensive defense-in-depth security measures to protect your analytical environments:
            </p>
            <ul className="list-disc pl-6 space-y-2 text-slate-300">
              <li>
                <strong className="text-white">sqlglot AST Whitelisting:</strong> Every generated query is parsed into an Abstract Syntax Tree to ensure it is strictly a read-only `SELECT` statement before execution.
              </li>
              <li>
                <strong className="text-white">Driver-Level Read-Only Mode:</strong> Database connections are opened using driver-level read-only flags (`mode=ro`), physically preventing modifications, drops, or table corruption.
              </li>
              <li>
                <strong className="text-white">Execution Bounds:</strong> Strict row caps (`LIMIT 1000`) and a maximum 5.0-second execution timeout guard against denial-of-service and unindexed table scans.
              </li>
            </ul>
          </section>

          {/* Section 5 */}
          <section className="space-y-4">
            <h2 className="text-xl font-bold text-white flex items-center gap-2.5 border-b border-white/10 pb-2">
              <FileCheck size={18} className="text-indigo-400" />
              5. Applicable Laws & Your Privacy Rights (GDPR & CCPA)
            </h2>
            <p>
              Asklytics complies with international privacy frameworks including the General Data Protection Regulation (GDPR), the California Consumer Privacy Act (CCPA), and applicable digital data protection standards:
            </p>
            <ul className="list-disc pl-6 space-y-2 text-slate-300">
              <li><strong className="text-white">Right to Access:</strong> You can request a full copy of your registered profile and conversation history.</li>
              <li><strong className="text-white">Right to Erasure ("Right to be Forgotten"):</strong> You may delete uploaded datasets, session history, or entire user accounts at any time.</li>
              <li><strong className="text-white">Right to Rectification:</strong> You can update inaccurate account data or revoke cookie consent preferences.</li>
              <li><strong className="text-white">No Sale of Personal Data:</strong> We do not engage in the sale of personal information as defined by CCPA/CPRA.</li>
            </ul>

            {/* Interactive Self-Service Controls */}
            <div className="p-5 rounded-2xl bg-slate-900/70 border border-white/10 mt-6 space-y-4">
              <div>
                <h3 className="text-sm font-semibold text-white">Self-Service Privacy Controls</h3>
                <p className="text-xs text-slate-400 mt-1">
                  Exercise your data access and erasure rights directly against the backend API (`GET /auth/my-data/export` &amp; `DELETE /auth/account`).
                </p>
              </div>

              {actionStatus && (
                <div className={`p-3 rounded-xl text-xs flex items-center gap-2 border ${
                  actionStatus.type === "success"
                    ? "bg-emerald-500/10 border-emerald-500/30 text-emerald-300"
                    : "bg-rose-500/10 border-rose-500/30 text-rose-300"
                }`}>
                  {actionStatus.type === "success" ? <CheckCircle2 size={15} /> : <AlertTriangle size={15} />}
                  <span>{actionStatus.text}</span>
                </div>
              )}

              {user ? (
                <div className="flex flex-wrap items-center gap-3">
                  <button
                    onClick={handleExport}
                    disabled={exporting}
                    className="inline-flex items-center gap-2 px-4 py-2 rounded-xl bg-indigo-600 hover:bg-indigo-500 disabled:opacity-50 text-white text-xs font-medium transition-colors cursor-pointer"
                  >
                    <Download size={14} />
                    {exporting ? "Exporting..." : "Export My Data (JSON)"}
                  </button>

                  {!confirmDelete ? (
                    <button
                      onClick={() => setConfirmDelete(true)}
                      className="inline-flex items-center gap-2 px-4 py-2 rounded-xl bg-rose-500/15 hover:bg-rose-500/25 border border-rose-500/30 text-rose-300 text-xs font-medium transition-colors cursor-pointer"
                    >
                      <Trash2 size={14} />
                      Delete Account &amp; Data
                    </button>
                  ) : (
                    <div className="flex items-center gap-2 bg-rose-950/50 border border-rose-500/40 px-3 py-1.5 rounded-xl">
                      <span className="text-xs text-rose-200">Confirm permanent deletion?</span>
                      <button
                        onClick={handleDeleteAccount}
                        disabled={deleting}
                        className="px-3 py-1 rounded-lg bg-rose-600 hover:bg-rose-500 text-white text-xs font-semibold cursor-pointer"
                      >
                        {deleting ? "Deleting..." : "Confirm Delete"}
                      </button>
                      <button
                        onClick={() => setConfirmDelete(false)}
                        className="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300 text-xs cursor-pointer"
                      >
                        Cancel
                      </button>
                    </div>
                  )}
                </div>
              ) : (
                <div className="text-xs text-slate-400">
                  <Link href="/login?redirect=/privacy" className="text-indigo-400 hover:text-indigo-300 underline font-medium">
                    Sign in to your account
                  </Link>{" "}
                  to export your data as JSON or permanently delete your account and uploaded files.
                </div>
              )}
            </div>
          </section>

          {/* Section 6 */}
          <section className="space-y-4">
            <h2 className="text-xl font-bold text-white flex items-center gap-2.5 border-b border-white/10 pb-2">
              6. Enforced Data Retention & Contact Information
            </h2>
            <p>
              Asklytics automatically enforces data retention cutoffs via backend lifecycle cleanup routines (`purge_expired_data`) and authentication token expiry:
            </p>
            <ul className="list-disc pl-6 space-y-1.5 text-slate-300 text-xs">
              <li><strong className="text-white">Analytics Chat Sessions:</strong> Expire after <strong>1 hour</strong> of inactivity.</li>
              <li><strong className="text-white">Uploaded CSV Workspaces:</strong> Ephemeral isolated SQLite datasets are automatically purged after <strong>24 hours</strong> (or immediately on account deletion).</li>
              <li><strong className="text-white">Saved Conversation History:</strong> Automatically pruned after <strong>30 days</strong> of inactivity.</li>
              <li><strong className="text-white">Access &amp; Refresh Credentials:</strong> Access JWTs expire after <strong>60 minutes</strong>; refresh JWTs expire after <strong>7 days</strong> and are server-revoked on logout.</li>
            </ul>
            <p>
              For privacy-related questions, data export requests, or security disclosures, please contact our team at:
            </p>
            <div className="p-4 rounded-xl bg-slate-900 border border-white/10 text-xs">
              <p className="font-semibold text-white">Asklytics Privacy & Security Office</p>
              <p className="text-slate-400 mt-1">Email: <span className="text-indigo-400">privacy@asklytics.io</span></p>
              <p className="text-slate-400">Subject: Data Subject Rights Request / Privacy Inquiry</p>
            </div>
          </section>
        </div>
      </main>

      {/* Footer */}
      <Footer />
    </div>
  );
}

