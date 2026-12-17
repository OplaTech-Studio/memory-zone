"use client";

import { Check } from "lucide-react";

interface ToastNotificationProps {
  message: string | null;
}

export default function ToastNotification({ message }: ToastNotificationProps) {
  if (!message) return null;
  return (
    <div
      role="status"
      aria-live="polite"
      className="fixed top-3 left-1/2 -translate-x-1/2 z-[60] bg-panel-2 border border-line-strong rounded-lg px-3.5 py-2 shadow-xl shadow-black/60 flex items-center gap-2 animate-slide-in motion-reduce:animate-none"
    >
      <Check className="w-3.5 h-3.5 text-ink shrink-0" aria-hidden="true" />
      <span className="text-xs font-medium text-ink">{message}</span>
    </div>
  );
}
