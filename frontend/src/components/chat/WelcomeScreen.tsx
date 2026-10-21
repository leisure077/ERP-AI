"use client";

import { CapabilityCard } from "@/lib/types";
import CapabilityCardComponent from "@/components/common/CapabilityCard";

const CARDS: CapabilityCard[] = [
  {
    icon: "📅",
    title: "临期与效期",
    description: "查询 30 天内到期的批次，区分可用与已失效试剂",
    prompt: "有哪些试剂 30 天内到期？按效期排序列出来",
  },
  {
    icon: "🧪",
    title: "批次库存",
    description: "查看某物料的全部批次、批号、效期与可用量",
    prompt: "查一下 R0103 的全部批次和可用量",
  },
  {
    icon: "💰",
    title: "多品牌比价",
    description: "同一试剂在不同品牌间的参考价对比与价差",
    prompt: "比较甲醇三个品牌的参考价，哪个最便宜",
  },
  {
    icon: "📋",
    title: "采购单与审批",
    description: "创建采购单、填写课题经费归属，走人工审批",
    prompt: "帮我创建一张采购单，采购两瓶甲醇",
  },
];

interface Props {
  onPromptClick: (prompt: string) => void;
}

export default function WelcomeScreen({ onPromptClick }: Props) {
  return (
    <div className="flex-1 flex flex-col items-center justify-center px-8">
      <div className="max-w-2xl w-full text-center">
        {/* 标题 */}
        <h1 className="text-2xl font-bold text-gray-900 mb-2">
          实验室耗材采购智能助手
        </h1>
        <p className="text-sm text-gray-500 mb-8">
          基于 Harness Engineering 架构 — 覆盖供应商资质、批次效期、品牌比价与采购审批
        </p>

        {/* 功能卡片 2x2 */}
        <div className="grid grid-cols-2 gap-4">
          {CARDS.map((card) => (
            <CapabilityCardComponent
              key={card.title}
              card={card}
              onClick={onPromptClick}
            />
          ))}
        </div>
      </div>
    </div>
  );
}
