"use client";
import { motion, type Variants } from "framer-motion";
import { ChartCard } from "./ChartCard";
import { AuditDrawer } from "./AuditDrawer";
import { Lightbulb, Sparkles, AlertTriangle, Filter, X, Download } from "lucide-react";
import type { DashboardResponse } from "@/lib/types";

interface Props {
  dashboard: DashboardResponse;
  showSQL?: boolean;
  onSuggestionClick?: (q: string) => void;
  onClearFilter?: (filterKey: string) => void;
  onExportCsv?: (sql: string) => void;
}

const fadeUp: Variants = {
  hidden: { opacity: 0, y: 14 },
  show:   { opacity: 1, y: 0, transition: { duration: 0.35 } },
};

const stagger: Variants = {
  hidden: {},
  show:   { transition: { staggerChildren: 0.08 } },
};

export function Dashboard({ dashboard, showSQL = false, onSuggestionClick, onClearFilter, onExportCsv }: Props) {
  const kpiCharts   = dashboard.charts.filter((c) => c.type === "kpi");
  const otherCharts = dashboard.charts.filter((c) => c.type !== "kpi");
  const activeFilters = Object.entries(dashboard.active_filters ?? {});
  const isTruncated = Boolean(dashboard.audit?.truncated);

  const kpiGrid =
    kpiCharts.length === 1 ? "grid-cols-1 max-w-xs"
    : kpiCharts.length === 2 ? "grid-cols-2"
    : "grid-cols-3";

  return (
    <motion.div
      variants={stagger}
      initial="hidden"
      animate="show"
      className="space-y-6"
    >
      {/* Title & Active Filters */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <motion.h2 variants={fadeUp} className="text-2xl font-semibold text-white tracking-tight">
          {dashboard.dashboard_title}
        </motion.h2>

        {dashboard.sql && onExportCsv && (
          <button
            onClick={() => onExportCsv(dashboard.sql!)}
            className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-300 hover:text-white bg-slate-900 hover:bg-slate-800 border border-slate-700 px-3 py-1.5 rounded-lg transition-colors"
            title="Download full query results as CSV"
          >
            <Download size={13} />
            Export CSV
          </button>
        )}
      </div>

      {/* Active Context Filter Chips */}
      {activeFilters.length > 0 && (
        <motion.div variants={fadeUp} className="flex flex-wrap items-center gap-2">
          <span className="inline-flex items-center gap-1 text-[11px] font-medium text-slate-400">
            <Filter size={12} className="text-indigo-400" />
            Active filters:
          </span>
          {activeFilters.map(([key, val]) => (
            <span
              key={key}
              className="inline-flex items-center gap-1.5 text-xs bg-indigo-950/60 text-indigo-200 border border-indigo-700/50 rounded-full px-2.5 py-1"
            >
              <span className="text-indigo-400 font-medium">{key}:</span> {val}
              {onClearFilter && (
                <button
                  onClick={() => onClearFilter(key)}
                  className="hover:text-white transition-colors"
                  title={`Remove ${key} filter`}
                >
                  <X size={12} />
                </button>
              )}
            </span>
          ))}
          {onClearFilter && activeFilters.length > 1 && (
            <button
              onClick={() => onClearFilter("*")}
              className="text-[11px] text-slate-400 hover:text-white underline ml-1"
            >
              Clear all
            </button>
          )}
        </motion.div>
      )}

      {/* Insight banner */}
      {dashboard.insight_summary && (
        <motion.div
          variants={fadeUp}
          className="flex gap-3 bg-indigo-950/40 border border-indigo-900/50 rounded-xl p-4"
        >
          <Lightbulb className="shrink-0 text-indigo-400 mt-0.5" size={16} />
          <p className="text-slate-300 text-sm leading-relaxed">{dashboard.insight_summary}</p>
        </motion.div>
      )}

      {/* Data Limitations & Partial Preview Warning */}
      {(dashboard.data_limitations || isTruncated) && (
        <motion.div
          variants={fadeUp}
          className="flex items-start justify-between gap-3 bg-amber-950/40 border border-amber-800/60 rounded-xl p-3.5"
        >
          <div className="flex gap-3">
            <AlertTriangle className="shrink-0 text-amber-400 mt-0.5" size={16} />
            <p className="text-amber-200 text-xs leading-relaxed">
              {dashboard.data_limitations ||
                `Partial preview: showing ${dashboard.audit?.rows_scanned ?? 1000} of ${dashboard.audit?.total_rows_available ?? "many"} rows.`}
            </p>
          </div>
          {isTruncated && dashboard.sql && onExportCsv && (
            <button
              onClick={() => onExportCsv(dashboard.sql!)}
              className="shrink-0 text-[11px] font-semibold text-amber-200 hover:text-white bg-amber-900/50 hover:bg-amber-800/60 border border-amber-700/60 px-2.5 py-1 rounded-md transition-colors"
            >
              Full CSV
            </button>
          )}
        </motion.div>
      )}

      {/* KPI cards row */}
      {kpiCharts.length > 0 && (
        <div className={`grid gap-4 ${kpiGrid}`}>
          {kpiCharts.map((c) => (
            <motion.div key={c.id} variants={fadeUp}>
              <ChartCard spec={c} />
            </motion.div>
          ))}
        </div>
      )}

      {/* Main charts grid */}
      {otherCharts.length > 0 && (
        <div className={`grid gap-5 ${otherCharts.length === 1 ? "grid-cols-1" : "grid-cols-1 md:grid-cols-2"}`}>
          {otherCharts.map((c) => (
            <motion.div key={c.id} variants={fadeUp}>
              <ChartCard spec={c} />
            </motion.div>
          ))}
        </div>
      )}

      {/* "How I Got This" Audit Drawer */}
      <motion.div variants={fadeUp}>
        <AuditDrawer audit={dashboard.audit} rawSql={dashboard.sql} />
      </motion.div>

      {/* AI-suggested follow-up questions */}
      {onSuggestionClick && dashboard.follow_up_suggestions && dashboard.follow_up_suggestions.length > 0 && (
        <motion.div variants={fadeUp} className="pt-2">
          <p className="flex items-center gap-1.5 text-slate-500 text-xs mb-2.5">
            <Sparkles size={12} className="text-indigo-400" />
            Suggested follow-ups
          </p>
          <div className="flex flex-wrap gap-2">
            {dashboard.follow_up_suggestions.map((q, i) => (
              <motion.button
                key={q}
                initial={{ opacity: 0, scale: 0.9 }}
                animate={{ opacity: 1, scale: 1 }}
                transition={{ delay: 0.3 + i * 0.06 }}
                onClick={() => onSuggestionClick(q)}
                className="text-xs text-indigo-300 bg-indigo-950/50 hover:bg-indigo-900/50 border border-indigo-800/50 hover:border-indigo-700 rounded-full px-3 py-1.5 transition-colors text-left"
              >
                {q}
              </motion.button>
            ))}
          </div>
        </motion.div>
      )}
    </motion.div>
  );
}
