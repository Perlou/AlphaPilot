import { expect, test } from "@playwright/test";

test("AlphaPilot M5 full console closed-loop smoke", async ({ page }) => {
  // 1. 登录 admin_u
  await page.goto("/login");
  await page.getByLabel("用户名").fill("admin_u");
  await page.getByLabel("密码").fill("Password123!");
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page.getByRole("heading", { name: "控制台总览" })).toBeVisible();

  // 2. 发起新研究任务（使用确定性 fake:scripted 路由）
  await page.goto("/runs?new=1");
  await page.locator("#new-run-goal").fill("E2E 低波动与低换手因子研究闭环");
  await page.locator("#new-run-model").selectOption("fake:scripted");
  await page.getByRole("button", { name: "创建并查看" }).click();

  await expect(page).toHaveURL(/\/runs\/run_/);
  const runUrl = page.url();
  const runId = new URL(runUrl).pathname.split("/").pop() ?? "";
  expect(runId).toMatch(/^run_/);

  // 3. SSE 时间线实时出现 plan 开始 与 gate holdout interrupt
  await expect(page.getByText(/plan 开始/)).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText(/interrupt enter · gate holdout/)).toBeVisible({ timeout: 30_000 });

  // 4. 跳审批中心处理 holdout 审批，并核对 hard_fail 复选框禁用
  await page.getByRole("link", { name: "去审批" }).first().click();
  await expect(page).toHaveURL(/\/approvals/);
  await expect(page.getByRole("heading", { name: "留出集审批" })).toBeVisible();

  // 若存在硬性否决候选，核验其复选框必须处于 disabled
  const hardFailCards = page.locator('[data-testid^="candidate-card-"]').filter({ hasText: "硬性否决" });
  if ((await hardFailCards.count()) > 0) {
    await expect(hardFailCards.first().locator('input[type="checkbox"]')).toBeDisabled();
  }

  // 勾选第一个可审批候选
  const enabledCheckboxes = page.locator('[data-testid^="candidate-card-"] input[type="checkbox"]:not([disabled])');
  await expect(enabledCheckboxes.first()).toBeVisible();
  await enabledCheckboxes.first().check();

  await page.locator("#approval-reason").fill("E2E 检验通过多重检验与经济学逻辑核查，批准查看留出集。");
  await page.getByRole("button", { name: /批准查看 holdout/ }).click();

  const dialog = page.getByRole("alertdialog", { name: "确认审批决策" });
  await expect(dialog).toBeVisible();
  const ackBox = dialog.locator('input[type="checkbox"]');
  if ((await ackBox.count()) > 0) {
    await ackBox.check();
  }
  await dialog.getByRole("button", { name: "确认批准" }).click();
  await expect(page.getByText(/已批准，系统将继续执行/)).toBeVisible();

  // 5. 等待 Worker 恢复执行并生成因子入库（register）审批单
  await expect
    .poll(
      async () => {
        await page.goto("/approvals?status=pending&kind=register");
        try {
          await page.getByRole("heading", { name: "因子入库审批" }).waitFor({ state: "visible", timeout: 2500 });
          return true;
        } catch {
          return false;
        }
      },
      { timeout: 30_000, intervals: [500, 1000] },
    )
    .toBe(true);

  const regCheckboxes = page.locator('[data-testid^="candidate-card-"] input[type="checkbox"]:not([disabled])');
  await expect(regCheckboxes.first()).toBeVisible();
  await regCheckboxes.first().check();

  await page.locator("#approval-reason").fill("E2E 留出集与回测验证一致，批准将该候选因子登记入库。");
  await page.getByRole("button", { name: /批准入库/ }).click();

  const regDialog = page.getByRole("alertdialog", { name: "确认审批决策" });
  await expect(regDialog).toBeVisible();
  const regAck = regDialog.locator('input[type="checkbox"]');
  if ((await regAck.count()) > 0) {
    await regAck.check();
  }
  await regDialog.getByRole("button", { name: "确认批准" }).click();
  await expect(page.getByText(/已批准，系统将继续执行/)).toBeVisible();

  // 6. 等待 Run 完成，查看报告并验证 ap://trial 溯源跳转高亮
  await expect
    .poll(
      async () => {
        await page.goto(`/runs/${runId}?tab=report`);
        try {
          await page.getByText("faithfulness ✓ 通过").waitFor({ state: "visible", timeout: 2500 });
          return true;
        } catch {
          return false;
        }
      },
      { timeout: 30_000, intervals: [500, 1000] },
    )
    .toBe(true);

  const trialRefBtn = page.getByTestId("trial-ref").first();
  await expect(trialRefBtn).toBeVisible();
  await trialRefBtn.click();
  await expect(page).toHaveURL(/tab=trials/);
  await expect(page.locator('[data-highlighted="true"]')).toBeVisible();

  // 7. 因子库：检查已入库因子存在，且合成数据因子禁止发起上线
  await page.goto("/factors");
  await expect(page.getByRole("heading", { name: "因子库看板" })).toBeVisible();
  await expect(page.getByText("合成数据").first()).toBeVisible();
  const promoteBtn = page.getByRole("button", { name: "发起上线" }).first();
  await expect(promoteBtn).toBeDisabled();

  // 8. 回测、模拟盘、告警与设置审计校验冒烟
  await page.goto("/backtests");
  await expect(page.getByRole("heading", { name: "回测记录" })).toBeVisible();

  await page.goto("/paper");
  await expect(page.getByRole("heading", { name: /模拟盘 ·/ })).toBeVisible();
  await expect(page.getByText("Kill-switch 风控总闸")).toBeVisible();

  await page.goto("/alerts");
  await expect(page.getByRole("heading", { name: "告警与监控日报" })).toBeVisible();

  await page.goto("/settings?tab=budget");
  await expect(page.getByRole("heading", { name: "设置与用量" })).toBeVisible();
  await page.getByRole("button", { name: "立即校验" }).click();
  await expect(page.getByText(/✓ 审计链完整/)).toBeVisible();
});
