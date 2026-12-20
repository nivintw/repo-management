// SPDX-FileCopyrightText: © 2026 Tyler Nivin
// SPDX-License-Identifier: MIT

// @ts-check
import { defineConfig } from "astro/config";
import starlight from "@astrojs/starlight";

export default defineConfig({
  site: "https://nivintw.github.io",
  base: "/repo-management",
  integrations: [
    starlight({
      title: "Repo Management",
      description: "YAML-config-driven GitHub repository manager",
      favicon: "/favicon.svg",
      logo: {
        src: "./src/assets/logo.svg",
        alt: "Repo Management",
      },
      social: [
        {
          icon: "github",
          label: "GitHub",
          href: "https://github.com/nivintw/repo-management",
        },
      ],
      editLink: {
        baseUrl: "https://github.com/nivintw/repo-management/edit/main/docs/",
      },
      lastUpdated: true,
      customCss: ["./src/styles/custom.css"],
      sidebar: [
        { label: "Home", link: "/" },
        { label: "CLI", slug: "cli" },
        {
          label: "Config reference",
          items: [
            { label: "Overview", slug: "config" },
            { label: "Settings", slug: "config/settings" },
            { label: "Actions", slug: "config/actions" },
            {
              label: "Deploy keys and autolinks",
              slug: "config/deploy-keys-and-autolinks",
            },
            {
              label: "Secrets and variables",
              slug: "config/secrets-and-variables",
            },
            { label: "Environments", slug: "config/environments" },
          ],
        },
        { label: "Rulesets", slug: "rulesets" },
        { label: "Projects board", slug: "projects" },
      ],
    }),
  ],
});
