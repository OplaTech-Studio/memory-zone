import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import { applyAppearance } from "@/lib/appearance";
import "./globals.css";

const geistSans = Geist({
  variable: "--font-geist-sans",
  subsets: ["latin"],
});

const geistMono = Geist_Mono({
  variable: "--font-geist-mono",
  subsets: ["latin"],
});

export const metadata: Metadata = {
  // No title: the page writes its own, and the one that comes later would win.
  description: "Personal long-term memory for AI agents, across projects.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html
      lang="en"
      className={`${geistSans.variable} ${geistMono.variable} h-full antialiased`}
      suppressHydrationWarning // the script below has set the look before React comes
    >
      <head>
        <script dangerouslySetInnerHTML={{ __html: `(${applyAppearance})()` }} />
      </head>
      <body className="min-h-full flex flex-col">{children}</body>
    </html>
  );
}
