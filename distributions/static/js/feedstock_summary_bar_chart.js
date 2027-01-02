// Set new default font family and font color to mimic Bootstrap's default styling
Chart.defaults.global.defaultFontFamily =
    'Nunito', '-apple-system,system-ui,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif';
Chart.defaults.global.defaultFontColor = '#858796';

const amountFormat = new Intl.NumberFormat("en", { maximumFractionDigits: 3 });
const smallAmountFormat = new Intl.NumberFormat("en", { maximumSignificantDigits: 3 });

function chartDefinition(type, labels, values, unit) {
    switch (type) {
        case 'barchart':
        case 'stacked_barchart':
            return barChartDefinition(labels, values, unit);
    }
}

function barChartDefinition(xlabels, data, unit) {
    const bg_colors = [
        "#04555e",
        "#943329",
        "#63a33c",
        "#f49a33",
        "#826937",
        "#fcc767"
    ]

    for (let i = 0; i < data.length; i++) {
        data[i].backgroundColor = bg_colors[i % bg_colors.length];
    }

    return {
        type: 'bar',
        data: {
            labels: xlabels,
            datasets: data,
        },
        options: {
            layout: {
                padding: {
                    left: 10,
                    right: 25,
                    top: 25,
                    bottom: 0
                }
            },
            legend: {
                display: false
            },
            maintainAspectRatio: false,
            scales: {
                yAxes: [{
                    gridLines: {
                        color: "rgb(234, 236, 244)",
                        zeroLineColor: "rgb(234, 236, 244)",
                        drawBorder: true,
                        borderDash: [2],
                        zeroLineBorderDash: [2]
                    },
                    scaleLabel: {
                        display: true,
                        labelString: unit
                    },
                    stacked: true,
                    ticks: {
                        beginAtZero: true,
                        padding: 10
                    }
                }],
                xAxes: [{
                    gridLines: {
                        display: false,
                        drawBorder: true
                    },
                    maxBarThickness: 100,
                    stacked: true,
                    ticks: {
                        beginAtZero: true,
                        maxTicksLimit: 12
                    }
                }]

            },
            tooltips: {
                titleMarginBottom: 10,
                titleFontColor: '#6e707e',
                titleFontSize: 14,
                backgroundColor: "rgb(255,255,255)",
                bodyFontColor: "#858796",
                borderColor: '#dddfeb',
                borderWidth: 1,
                xPadding: 15,
                yPadding: 15,
                displayColors: false,
                caretPadding: 10,
                callbacks: {
                    label: function (tooltipItem, chart) {
                        const datasetLabel = chart.datasets[tooltipItem.datasetIndex].label || '';
                        const amount = tooltipItem.yLabel;
                        const format = Math.abs(amount) < 1 ? smallAmountFormat : amountFormat;
                        return `${datasetLabel}: ${format.format(amount)} ${unit}`.trim();
                    }
                }
            },
        }
    }
}
