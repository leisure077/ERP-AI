"use client";

import { useEffect, useState } from "react";
import { X, AlertTriangle } from "lucide-react";
import { Citation, CitationResolveResult } from "@/lib/types";
import { resolveCitation } from "@/lib/api";

interface Props {
  citation: Citation | null;
  onClose: () => void;
}

// 只展示判断需要的字段，不把 20 个字段全倒出来
const FIELD_MAP: Record<string, Array<[string, string]>> = {
  item: [
    ["name", "名称"],
    ["sku", "物料编码"],
    ["brand", "品牌"],
    ["spec", "规格"],
    ["ref_price", "参考单价"],
    ["unit", "单位"],
    ["safety_stock", "安全库存"],
    ["storage_label", "存储条件"],
    ["hazard_label", "危化分类"],
  ],
  lot: [
    ["name", "名称"],
    ["batch_no", "批号"],
    ["on_hand", "账面库存"],
    ["usable", "当前可用"],
    ["state_label", "状态"],
    ["days_to_expiry", "剩余天数"],
    ["lot_expiry", "有效期"],
    ["warehouse", "仓库"],
    ["location", "库位"],
  ],
  supplier: [
    ["name", "名称"],
    ["code", "编码"],
    ["credit_rating", "信用评级"],
    ["hazard_license", "危化资质"],
    ["status_label", "状态"],
  ],
  order: [
    ["order_no", "单号"],
    ["supplier_name", "供应商"],
    ["total_amount", "总额"],
    ["status_label", "状态"],
    ["expected_date", "期望到货"],
    ["project_code", "课题编号"],
  ],
};
FIELD_MAP.order_line = FIELD_MAP.order;

function formatValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? "是" : "否";
  return String(value);
}

/**
 * 引用详情抽屉。
 *
 * 与脚注区的分工：脚注区渲染的是消息里的快照，永不失败；
 * 这里才发起实时请求，因此可能出现"记录已不存在"——
 * 那种情况显示后端给的 message，而不是空白或报错。
 */
export default function CitationDetail({ citation, onClose }: Props) {
  const [result, setResult] = useState<CitationResolveResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const id = citation?.id;

  useEffect(() => {
    if (!citation || !id) return;
    // 聚合引用没有单条记录可取，不发这个请求
    if (citation.kind === "query") return;

    let alive = true;
    setLoading(true);
    setResult(null);
    setError(null);

    resolveCitation(id)
      .then((data) => {
        if (alive) setResult(data);
      })
      .catch(() => {
        // 与"记录不存在"区分：这是连不上服务
        if (alive) setError("无法连接服务，暂时取不到实时详情");
      })
      .finally(() => {
        if (alive) setLoading(false);
      });

    return () => {
      alive = false;
    };
  }, [citation, id]);

  useEffect(() => {
    if (!citation) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [citation, onClose]);

  if (!citation) return null;

  const targetSku = typeof citation.target?.sku === "string" ? citation.target.sku : undefined;
  const currentSku = typeof result?.line?.sku === "string" ? result.line.sku : undefined;
  const drifted = Boolean(targetSku && currentSku && targetSku !== currentSku);
  const asOfShifted = Boolean(result?.as_of && citation.as_of && result.as_of !== citation.as_of);
  const fields = result?.kind ? FIELD_MAP[result.kind] : undefined;

  return (
    <div
      className="fixed inset-0 z-50 bg-black/20 flex justify-end"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
    >
      <div
        className="w-[420px] max-w-full h-full bg-white shadow-xl overflow-y-auto"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="flex items-center justify-between px-4 py-3 border-b border-gray-200">
          <span className="text-sm font-medium text-gray-800">引用详情</span>
          <button
            type="button"
            onClick={onClose}
            className="text-gray-400 hover:text-gray-600"
            title="关闭（Esc）"
          >
            <X size={16} />
          </button>
        </div>

        {/* 引用时的样子：来自消息快照，永远能显示 */}
        <div className="px-4 py-3 bg-gray-50 border-b border-gray-100">
          <div className="text-[11px] text-gray-400 mb-1">
            引用时的描述（快照）
            {citation.what_if && (
              <span className="ml-2 text-[10px] text-amber-700 bg-amber-50 border border-amber-200 rounded px-1">
                推演
              </span>
            )}
          </div>
          <p className="text-sm text-gray-700 leading-relaxed">{citation.label}</p>
          <p className="text-[11px] text-gray-400 mt-1">
            基准日 {citation.as_of} · {citation.id}
          </p>
        </div>

        <div className="px-4 py-3 space-y-2">
          <div className="text-[11px] text-gray-400">当前状态</div>

          {citation.kind === "query" && (
            <p className="text-sm text-gray-500">聚合结果没有对应的单条记录，无法打开详情。</p>
          )}

          {citation.kind !== "query" && loading && (
            <p className="text-sm text-gray-400">读取中…</p>
          )}

          {error && <p className="text-sm text-red-500">{error}</p>}

          {result && !result.found && (
            <p className="text-sm text-gray-500">{result.message}</p>
          )}

          {result?.found && fields && (
            <>
              {asOfShifted && (
                <p className="text-[11px] text-amber-600">
                  引用基于 {citation.as_of}，当前基准日 {result.as_of}，数值可能已变化。
                </p>
              )}

              {drifted && (
                <p className="flex items-start gap-1 text-[11px] text-amber-700 bg-amber-50 border border-amber-200 rounded px-2 py-1">
                  <AlertTriangle size={12} className="mt-0.5 shrink-0" />
                  该明细行已变更：引用时为 {targetSku}，当前为 {currentSku}。
                </p>
              )}

              <table className="w-full text-[13px]">
                <tbody>
                  {fields.map(([key, label]) => (
                    <tr key={key} className="border-b border-gray-50 last:border-0">
                      <td className="py-1 pr-2 text-gray-400 whitespace-nowrap align-top">{label}</td>
                      <td className="py-1 text-gray-700 break-all">
                        {formatValue(result.data?.[key])}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>

              {result.line && (
                <div className="mt-2 pt-2 border-t border-gray-100">
                  <div className="text-[11px] text-gray-400 mb-1">该明细行</div>
                  <p className="text-[13px] text-gray-700">
                    第 {String(result.line.line_no)} 行 · {formatValue(result.line.sku)} ·{" "}
                    {formatValue(result.line.name)} · {formatValue(result.line.quantity)} ×{" "}
                    {formatValue(result.line.unit_price)}
                  </p>
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
