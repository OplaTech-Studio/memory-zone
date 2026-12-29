import Link from "next/link";

export default function NotFound() {
  return (
    <main className="min-h-screen flex flex-col items-center justify-center gap-2 p-6 bg-canvas text-center">
      <title>Memory Zone</title>
      <h1 className="text-sm font-semibold text-ink">There is no page at this address</h1>
      <Link href="/" className="text-sm text-ink underline underline-offset-2 decoration-line-strong hover:decoration-ink">
        Go to the dashboard
      </Link>
    </main>
  );
}
