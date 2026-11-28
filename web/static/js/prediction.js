const form = document.getElementById("singlePredictForm");
const presets = {
    "near-expiry": {
        Initial_Stock: 100, Sold_Quantity: 60, Remaining_Stock: 40, Expiry_Days_Left: 1,
        Price: 25000, Discount_Applied: 10, "Temperature_(°C)": 27.5, Historical_Avg_Sales: 50,
    },
    "fast-selling": {
        Initial_Stock: 100, Sold_Quantity: 95, Remaining_Stock: 5, Expiry_Days_Left: 8,
        Price: 18000, Discount_Applied: 0, "Temperature_(°C)": 5, Historical_Avg_Sales: 85,
    },
};
const result = document.getElementById("singlePredictResult");
const status = document.getElementById("prediction-status");
const scorePanel = document.getElementById("prediction-score-panel");
const score = document.getElementById("prediction-score");
const meter = document.getElementById("prediction-meter");
const presetStatus = document.getElementById("preset-status");
const controls = form.querySelectorAll("input, button");
const percent = new Intl.NumberFormat("id-ID", { style: "percent", maximumFractionDigits: 1 });
const riskLabels = { High: "Risiko tinggi", Medium: "Risiko sedang", Low: "Risiko rendah" };

form.querySelector(".demo-presets").hidden = false;
form.querySelector(".demo-actions").hidden = false;
form.querySelectorAll("[data-preset]").forEach((button) => {
    button.addEventListener("click", () => {
        for (const [field, value] of Object.entries(presets[button.dataset.preset])) {
            form.elements.namedItem(field).value = value;
        }
        result.hidden = true;
        presetStatus.textContent = "Skenario " + button.textContent.trim() + " dimuat. Pilih Hitung risiko.";
    });
});
form.addEventListener("input", () => { result.hidden = true; });
form.addEventListener("reset", () => {
    result.hidden = true;
    presetStatus.textContent = "Isian kembali ke nilai awal.";
});
form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!form.reportValidity()) return;
    const values = Object.fromEntries(Array.from(new FormData(form), ([field, value]) => [field, Number(value)]));
    controls.forEach((control) => { control.disabled = true; });
    scorePanel.hidden = true;
    result.dataset.state = "loading";
    status.textContent = "Sedang menghitung risiko…";
    result.hidden = false;

    try {
        const response = await fetch(form.dataset.predictUrl, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(values),
        });
        if (response.status === 400) {
            result.dataset.state = "error";
            status.textContent = "Periksa format angka dan batas nilai pada isian Anda.";
            return;
        }
        if (!response.ok) throw new Error("Prediction request failed");
        const { waste_proba: probability, risk_level: risk } = await response.json();
        result.dataset.state = risk.toLowerCase();
        status.textContent = riskLabels[risk];
        score.textContent = percent.format(probability);
        meter.value = probability;
        scorePanel.hidden = false;
    } catch {
        result.dataset.state = "error";
        status.textContent = "Prediksi belum bisa ditampilkan. Coba hitung lagi.";
    } finally {
        controls.forEach((control) => { control.disabled = false; });
    }
});
