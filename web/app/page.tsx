import { redirect } from "next/navigation";

// The site opens on the Live page.
export default function Home() {
  redirect("/live");
}
