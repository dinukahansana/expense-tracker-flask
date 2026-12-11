"use strict";

(() => {
    const chartData = document.getElementById("dashboard-chart-data");
    if (!chartData) return;
    if (!window.Chart) {
        for (const plot of document.querySelectorAll(".chart-plot")) {
            const message = document.createElement("p");
            message.className = "form-hint";
            message.textContent = "Chart unavailable. Your expenses and totals are still shown above.";
            plot.replaceChildren(message);
        }
        return;
    }

    const data = JSON.parse(chartData.textContent);
    const palette = ["#258b68", "#327fb0", "#c5833f", "#805da9", "#408e92", "#aa597a"];
    const amount = new Intl.NumberFormat("en-LK", {maximumFractionDigits: 2});
    const format = value => `Rs. ${amount.format(value)}`;
    let charts = [];

    function render() {
        for (const chart of charts) chart.destroy();
        const style = getComputedStyle(document.documentElement);
        const token = name => style.getPropertyValue(name).trim();
        const primary = token("--primary");
        const text = token("--text-secondary");
        Chart.defaults.font.family = token("--font-family");
        Chart.defaults.color = text;
        const base = {
            responsive: true,
            maintainAspectRatio: false,
            animation: matchMedia("(prefers-reduced-motion: reduce)").matches ? false : {duration: 200},
        };
        const tooltip = {
            callbacks: {label: ctx => `${ctx.label}: ${format(typeof ctx.parsed === "number" ? ctx.parsed : ctx.parsed.y)}`},
        };
        const axes = {
            y: {beginAtZero: true, grid: {color: token("--border")}, ticks: {callback: value => format(value)}},
            x: {grid: {display: false}, ticks: {maxRotation: 0}},
        };
        charts = [
            new Chart(document.getElementById("pieChart"), {
                type: "doughnut",
                data: {
                    labels: data.categories,
                    datasets: [{
                        data: data.amounts,
                        backgroundColor: data.categories.map((_, index) => index < palette.length
                            ? palette[index] : `hsl(${Math.round(index * 137.5) % 360} 44% 48%)`),
                        borderColor: token("--surface"),
                        borderWidth: 2,
                    }],
                },
                options: {...base, cutout: "64%", plugins: {
                    legend: {position: "bottom", labels: {usePointStyle: true, boxWidth: 8, padding: 14}}, tooltip,
                }},
            }),
            new Chart(document.getElementById("barChart"), {
                type: "bar",
                data: {labels: data.categories, datasets: [{data: data.amounts, backgroundColor: primary, borderRadius: 5, maxBarThickness: 40}]},
                options: {...base, scales: axes, plugins: {legend: {display: false}, tooltip}},
            }),
            new Chart(document.getElementById("trendChart"), {
                type: "line",
                data: {labels: data.months, datasets: [{
                    data: data.trend, borderColor: primary, backgroundColor: token("--primary-light"),
                    borderWidth: 2, pointRadius: 3, pointHoverRadius: 5, fill: true, tension: .25,
                }]},
                options: {...base, scales: axes, plugins: {legend: {display: false}, tooltip}},
            }),
        ];
    }

    render();
    document.addEventListener("expense-theme-change", render);
})();
