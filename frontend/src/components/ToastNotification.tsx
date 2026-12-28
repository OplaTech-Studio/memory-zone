"use client";

interface ToastNotificationProps {
  message: string | null;
  /** Higher up, where the figures of the graph view take the bottom edge. */
  raised: boolean;
}

/** At the bottom of the content: the header, the sidebar and the buttons of a view stay free. */
export default function ToastNotification({ message, raised }: ToastNotificationProps) {
  return (
    // Always there, so a screen reader hears the text that is put into it.
    <div
      role="status"
      className={`fixed inset-x-4 lg:left-[240px] z-[60] flex justify-center pointer-events-none ${
        raised ? "bottom-44 sm:bottom-28" : "bottom-4"
      }`}
    >
      {message && (
        <p
          key={message}
          className="max-w-md bg-panel-2 border border-line-strong rounded-lg px-3.5 py-2 shadow-xl shadow-black/60 text-xs font-medium leading-relaxed text-ink animate-slide-in motion-reduce:animate-none"
        >
          {message}
        </p>
      )}
    </div>
  );
}
