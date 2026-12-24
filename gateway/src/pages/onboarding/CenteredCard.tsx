import type { ComponentProps, ReactNode } from "react";
import LinkNoticeBanner from "../../layout/LinkNoticeBanner";
import AuthLayout from "../auth/AuthLayout";
import { SignedInFooter } from "./BuddyFrame";

export default function CenteredCard({
  title,
  subtitle,
  width,
  children,
}: {
  title: string;
  subtitle: ReactNode;
  width?: ComponentProps<typeof AuthLayout>["width"];
  children: ReactNode;
}) {
  return (
    <AuthLayout heading={title} subheading={subtitle} width={width} footer={<SignedInFooter />}>
      <LinkNoticeBanner />
      {children}
    </AuthLayout>
  );
}
