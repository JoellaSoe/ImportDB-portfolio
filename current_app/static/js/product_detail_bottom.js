  document.addEventListener('DOMContentLoaded', function() {
      console.log('Document is ready');

      const pos = sessionStorage.getItem('scrollPos');
      if (pos !== null) {
          window.scrollTo(0, parseInt(pos, 10));
          sessionStorage.removeItem('scrollPos');
      }

      setupRefreshKeepaButton();

      // Toggle Battery Fields based on NeedsBattery checkbox
      toggleBatteryFields();
      const needsBatteryElement = document.getElementById('needs_battery');
      if (needsBatteryElement) {
          needsBatteryElement.addEventListener('change', toggleBatteryFields);
      }

      // Initialize Carousel
      var myCarousel = document.querySelector('#productCarousel');
      if (myCarousel) {
          var carousel = new bootstrap.Carousel(myCarousel, {
              interval: 5000,
              ride: 'carousel'
          });
      }

      $(function() {
        $('#keepa_domain_picker').select2();

        $('#keepa_domain_picker').on('change', function() {
            const domain = $(this).val();
            const params = new URLSearchParams(window.location.search);
            params.set('keepa_domain', domain);
            window.location.search = params.toString();
        });
      });

      $(function() {
          $('.select2-marketplace').select2();
          $('#marketplace_picker').on('change', function() {
              const mp = $(this).val();
              // reload, preserving other GET params if needed:
              const params = new URLSearchParams(window.location.search);
              params.set('marketplace', mp);
              window.location.search = params.toString();
          });
      });

      // Initialize the sales bar chart with initial data
      initializeChart([], [], window.PRODUCT_DETAIL_CONFIG.period);
      fetchProductDetailSalesData();

      // Handle form submission for filtering sales data (AJAX)
      const salesDataForm = document.getElementById('salesDataForm');
      if (salesDataForm) {
          salesDataForm.addEventListener('submit', function(event) {
              event.preventDefault(); // Prevent default form submission
              fetchSalesData();
          });
      }
  });

    // -------------------- KEEPPA GRAPH CODE (FIXED) --------------------

    loadKeepaGraph();

    async function loadKeepaGraph() {
        const pi = document.getElementById("productInfo");
        const asin = pi?.getAttribute("data-asin");
        const domain = pi?.getAttribute("data-keepa-domain") || "3";

        if (!asin) return;

        try {
            const productId = pi?.getAttribute("data-product-id");

            const resp = await fetch(`/product/${productId}/keepa_data?keepa_domain=${domain}`, {
                credentials: "same-origin"
            });

            const data = await resp.json();

            if (!resp.ok || !data.ok) {
                console.error("Keepa load failed:", data.error || resp.status);
                return;
            }

            if (
                data.keepaGraph &&
                (
                    data.keepaGraph.amazon.length +
                    data.keepaGraph.new.length +
                    data.keepaGraph.used.length +
                    data.keepaGraph.rank.length +
                    data.keepaGraph.buybox.length
                ) > 0
            ) {
                buildKeepaGraph(data.keepaGraph);
            }

            if (data.monthly_sold !== null) {
                const el = document.getElementById("keepaMonthlySold");
                if (el) el.textContent = data.monthly_sold;
            }

            if (data.last_buybox !== null) {
                const el = document.getElementById("keepaLastBuybox");
                if (el) el.textContent = `${data.currency}${Number(data.last_buybox).toFixed(2)}`;
            }

            if (data.avg_buybox !== null) {
                const el = document.getElementById("keepaAvgBuybox");
                if (el) el.textContent = `${data.currency}${Number(data.avg_buybox).toFixed(2)}`;
            }

        } catch (err) {
            console.error("Keepa AJAX error:", err);
        }
    }


      function buildKeepaGraph(keepaGraph) {
          // Convert Keepa timestamps
          function priceConvert(data) {
              return data
                  .map(d => ({
                      x: new Date((d.ts * 60000) + Date.UTC(2011, 0, 1)),
                      y: d.value / 100
                  }))
                  .filter(p => p.x.getFullYear() > 2015); // drop bogus old data
          }

          function rankConvert(data) {
              return data
                  .map(d => ({
                      x: new Date((d.ts * 60000) + Date.UTC(2011, 0, 1)),
                      y: d.value
                  }))
                  .filter(p => p.x.getFullYear() > 2015); // drop bogus old data
          }

          // Convert datasets
          const amazon = priceConvert(keepaGraph.amazon);
          const newp   = priceConvert(keepaGraph.new);
          const used   = priceConvert(keepaGraph.used);
          const rank   = rankConvert(keepaGraph.rank);
          const buybox = priceConvert(keepaGraph.buybox);

          // Determine if ANY dataset has data
          const datasets = [amazon, newp, used, rank, buybox].filter(s => s.length > 0);
          if (datasets.length === 0) return;

          // Compute global min & max timestamps
          const fullMin = Math.min(...datasets.map(s => s[0].x.getTime()));
          const fullMax = Math.max(...datasets.map(s => s[s.length - 1].x.getTime()));

          // Tooltip logic
          function findClosestBefore(data, ts) {
              let best = null;
              for (let i = 0; i < data.length; i++) {
                  if (data[i].x.getTime() <= ts) best = data[i];
                  else break;
              }
              return best;
          }

          const tooltipCallbacks = {
              callbacks: {
                  beforeBody(context) {
                      const hovered = context[0].parsed.x;
                      const chart = context[0].chart;

                      function build(label, dataset, isPrice) {
                          const best = findClosestBefore(dataset.data, hovered);
                          if (!best) return `${label}: (no data)`;
                          const currency = window.PRODUCT_DETAIL_CONFIG.currency;

                          return isPrice
                              ? `${label}: ${currency}${best.y.toFixed(2)}`
                              : `${label}: ${best.y.toLocaleString()}`;
                      }

                      return [
                          build("Amazon", chart.data.datasets[0], true),
                          build("New", chart.data.datasets[1], true),
                          build("Used", chart.data.datasets[2], true),
                          build("Rank", chart.data.datasets[3], false),
                          build("BuyBox", chart.data.datasets[4], true)
                      ];
                  }
              }
          };

          // Build ChartJS graph
          const ctx = document.getElementById("keepaProductChart");
          const chart = new Chart(ctx, {
              type: "line",
              data: {
                  datasets: [
                      { label: "Amazon",  data: amazon, borderColor: "#2878ff", pointRadius: 0, stepped: true, borderWidth: 2, yAxisID: "price", hidden: true},
                      { label: "New",     data: newp,   borderColor: "#ff00aa", pointRadius: 0, stepped: true, borderWidth: 2, yAxisID: "price", hidden: true },
                      { label: "Used",    data: used,   borderColor: "#AA55FF", pointRadius: 0, stepped: true, borderWidth: 2, yAxisID: "price", hidden: true },
                      { label: "Rank",    data: rank,   borderColor: "#00aa00", pointRadius: 0, fill: true, borderWidth: 1.5, yAxisID: "rank" },
                      { label: "BuyBox",  data: buybox, borderColor: "#ff6600", pointRadius: 0, stepped: true, borderWidth: 2, yAxisID: "price" }
                  ]
              },
              options: {
                  interaction: { mode: "nearest", intersect: false, axis: "x" },
                  plugins: { tooltip: tooltipCallbacks },
                  scales: {
                      x: { type: "time" },
                      price: { position: "left", title: { display: true, text: "Price (€)" } },
                      rank:  { position: "right", grid: { drawOnChartArea: false }, title: { display: true, text: "Sales Rank" } }
                  }
              }
          });

          // ---- DATE RANGE FILTER ---- //
          const buttons = document.querySelectorAll("#keepaProductRanges button");
          const rangeLabel = document.getElementById("keepaProductRangeLabel");

          function setRange(range) {
              const now = fullMax;
              let min = fullMin;
              let label = "";

              const ranges = {
                  "1D":  [now - 1*86400000, "Showing last 1 day"],
                  "1W":  [now - 7*86400000, "Showing last 1 week"],
                  "1M":  [now - 30*86400000, "Showing last 1 month"],
                  "3M":  [now - 90*86400000, "Showing last 3 months"],
                  "1Y":  [now - 365*86400000, "Showing last 1 year"],
                  "ALL": [fullMin, "Showing all available data"]
              };

              [min, label] = ranges[range];

              chart.options.scales.x.min = min;
              chart.options.scales.x.max = fullMax;
              chart.update();

              rangeLabel.textContent = label;

              buttons.forEach(b => b.classList.remove("active"));
              document.querySelector(`[data-range="${range}"]`).classList.add("active");
          }

          // Default
          setRange("3M");

          // Hook up buttons
          buttons.forEach(btn => {
              btn.addEventListener("click", () => setRange(btn.dataset.range));
          });
      }


  // 2) Before the page unloads (any form submit, marketplace change, etc.), save scroll
  window.addEventListener('beforeunload', () => {
      sessionStorage.setItem('scrollPos', window.scrollY);
  });

  /**
   * Toggles the visibility of battery-related fields based on the NeedsBattery checkbox.
   */
  function toggleBatteryFields() {
      const needsBattery = document.getElementById('needs_battery');
      if (!needsBattery) return;
      const batteryFields = document.querySelectorAll('.battery-field');
      batteryFields.forEach(field => {
          field.style.display = needsBattery.checked ? 'block' : 'none';
      });
  }

  /**
   * Toggles the visibility of custom date range inputs based on the selected period.
   * @param {string} selectedPeriod - The currently selected period.
   */
  function toggleCustomRange(selectedPeriod) {
      const customRangeDiv = document.getElementById('customRangeInputs');
      if (!customRangeDiv) return;
      customRangeDiv.style.display = (selectedPeriod === 'custom') ? 'block' : 'none';
  }

      function setupRefreshKeepaButton() {
      const btn = document.getElementById("refreshKeepaBtn");
      if (!btn) return;

      btn.addEventListener("click", async () => {
          const pi = document.getElementById("productInfo");
          const asin = pi?.getAttribute("data-asin");
          if (!asin) {
              alert("ASIN missing, cannot refresh Keepa.");
              return;
          }

          btn.disabled = true;
          btn.textContent = "Refreshing…";

          try {
              const domain = document.getElementById("keepa_domain_picker").value;

              const resp = await fetch(`/refresh_keepa/${asin}?keepa_domain=${domain}`, {
                  method: "POST",
                  credentials: "same-origin",
                  headers: {
                      "X-CSRFToken": document.querySelector('meta[name="csrf-token"]')?.content || ""
                  }
              });

              const data = await resp.json();

              if (!data.success) {
                  alert("Keepa refresh failed: " + (data.error || "unknown error"));
                  return;
              }

              const params = new URLSearchParams(window.location.search);
              params.set('keepa_domain', domain);
              params.set('_', Date.now());
              window.location.search = params.toString();

          } catch (err) {
              console.error(err);
              alert("Network error refreshing Keepa.");
          }

      });
  }

  /**
   * Initializes the Chart.js bar chart with the provided labels and data.
   * @param {Array} labels - The labels for the X-axis.
   * @param {Array} data - The data points for the chart.
   * @param {string} period - The selected period to determine time unit.
   */
  function initializeChart(labels, data, period) {
      const ctx = document.getElementById('salesBarChart');
      if (!ctx) return;

      window.salesBarChart = new Chart(ctx.getContext('2d'), {
          type: 'bar',
          data: {
              labels: labels,
              datasets: [{
                  label: 'Units Sold',
                  data: data,
                  backgroundColor: 'rgba(54, 162, 235, 0.6)',
                  borderColor: 'rgba(54, 162, 235, 1)',
                  borderWidth: 1
              }]
          },
          options: {
              responsive: true,
              plugins: {
                  title: {
                      display: true,
                      text: 'Sales Data - Units Sold'
                  },
                  tooltip: {
                      mode: 'index',
                      intersect: false,
                  },
                  legend: {
                      display: true,
                      position: 'top',
                  }
              },
              scales: {
                  x: {
                      type: 'time',
                      time: {
                          unit: getTimeUnit(period),
                          tooltipFormat: 'PP',
                          displayFormats: {
                              hour: 'MMM d, hA',
                              day: 'MMM d',
                              week: 'MMM d',
                              month: 'MMM yyyy',
                              quarter: 'MMM yyyy',
                              year: 'yyyy'
                          }
                      },
                      title: {
                          display: true,
                          text: 'Date'
                      }
                  },
                  y: {
                      beginAtZero: true,
                      title: {
                          display: true,
                          text: 'Units Sold'
                      }
                  }
              }
          }
      });
  }

  /**
   * Updates the existing Chart.js bar chart with new labels and data.
   * @param {Array} labels - The new labels for the X-axis.
   * @param {Array} data - The new data points for the chart.
   * @param {string} period - The selected period to determine time unit.
   */
  function updateChart(labels, data, period) {
      if (!window.salesBarChart) return;
      window.salesBarChart.data.labels = labels;
      window.salesBarChart.data.datasets[0].data = data;
      window.salesBarChart.options.scales.x.time.unit = getTimeUnit(period);
      window.salesBarChart.update();
  }

  /**
   * Determines the appropriate time unit for the X-axis based on the selected period.
   * @param {string} period - The selected period.
   * @returns {string} - The time unit for the chart.
   */
  function getTimeUnit(period) {
      switch(period) {
          case 'past_day':       return 'hour';
          case 'past_week':      return 'day';
          case 'past_month':
          case 'past_3_months':
          case 'past_6_months':  return 'day';
          case 'past_year':      return 'month';
          case 'all_time':       return 'month';
          case 'custom':         return 'day';
          default:               return 'day';
      }
  }

  function updateSkuDropdown(skusData, selectedSku) {
    const skuSelect = document.getElementById('sku');
    if (!skuSelect) return;

    const currentValue = selectedSku ? String(selectedSku) : skuSelect.value;

    skuSelect.innerHTML = '<option value="">-- Select SKU --</option>';

    skusData.forEach(item => {
        const option = document.createElement('option');
        option.value = item.sku_id;
        option.textContent = `${item.seller_sku} (ID: ${item.sku_id})`;

        if (String(item.sku_id) === String(currentValue)) {
            option.selected = true;
        }

        skuSelect.appendChild(option);
    });
  }

  function fetchProductDetailSalesData() {
      const periodSelect = document.getElementById('period');
      const period = periodSelect ? periodSelect.value : 'past_month';

      const custom_start = document.getElementById('custom_start')
          ? document.getElementById('custom_start').value
          : '';

      const custom_end = document.getElementById('custom_end')
          ? document.getElementById('custom_end').value
          : '';

      const skuSelect = document.getElementById('sku');
      const sku = skuSelect ? (skuSelect.value || '').trim() : '';

      const marketplacePicker = document.getElementById('marketplace_picker');
      const marketplace = marketplacePicker ? marketplacePicker.value : window.PRODUCT_DETAIL_CONFIG.marketplace;

      const productId = window.PRODUCT_DETAIL_CONFIG.productId;

      const params = new URLSearchParams();
      params.set('marketplace', marketplace);
      params.set('period', period);

      if (period === 'custom') {
          params.set('custom_start', custom_start);
          params.set('custom_end', custom_end);
      }

      if (sku) {
          params.set('sku', sku);
      }

      showLoading(true);

      fetch(`/product/${productId}/sales_data?${params.toString()}`, {
          credentials: 'same-origin'
      })
          .then(response => response.json())
          .then(data => {
              if (!data.ok) {
                  throw new Error(data.error || 'Failed loading sales data');
              }

              updateChart(data.chart_labels || [], data.chart_units_sold || [], period);
              updateSalesTable(data.sales_data || []);
              updateSkuDropdown(data.skus_data || [], data.sku);
              showLoading(false);
          })
          .catch(error => {
              console.error(error);
              showLoading(false);
          });
  }

  function fetchSalesData() {
    fetchProductDetailSalesData();
  }

  /**
   * Updates the sales data table with new data.
   * @param {Array} tableData - Array of sales data objects.
   */
  function updateSalesTable(tableData) {
      const tableBody = document.getElementById('salesDataTableBody');
      if (!tableBody) return;

      // Clear existing table rows
      tableBody.innerHTML = '';

      if (!tableData || tableData.length === 0) {
          const noDataRow = document.createElement('tr');
          const noDataCell = document.createElement('td');
          noDataCell.colSpan = 5;
          noDataCell.textContent = 'No sales data available for the selected period.';
          noDataRow.appendChild(noDataCell);
          tableBody.appendChild(noDataRow);
          return;
      }

      // Populate table with new data
      tableData.forEach(row => {
          const tr = document.createElement('tr');

          const tdSKU = document.createElement('td');
          tdSKU.textContent = row.sku_id;
          tr.appendChild(tdSKU);

          const tdOrderCount = document.createElement('td');
          tdOrderCount.textContent = row.order_count;
          tr.appendChild(tdOrderCount);

          const tdOrderItemCount = document.createElement('td');
          tdOrderItemCount.textContent = row.order_item_count;
          tr.appendChild(tdOrderItemCount);

          const tdUnitsSold = document.createElement('td');
          tdUnitsSold.textContent = row.unit_count;
          tr.appendChild(tdUnitsSold);

          const tdTotalSales = document.createElement('td');
          const total = (typeof row.total_sales === 'number') ? row.total_sales : parseFloat(row.total_sales || 0);
          tdTotalSales.textContent = `${total.toFixed(2)} EUR`;
          tr.appendChild(tdTotalSales);

          tableBody.appendChild(tr);
      });
  }

  /**
   * Shows or hides a loading indicator.
   * @param {boolean} show - Whether to show the loading indicator.
   */
  function showLoading(show) {
      const spinner = document.getElementById('loadingSpinner');
      if (spinner) spinner.style.display = show ? 'block' : 'none';
  }
