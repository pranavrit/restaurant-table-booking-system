/**
 * Restaurant Table Booking System - Frontend Script (app.js)
 * 
 * This file handles user interface interactions:
 * - Switching between light and dark mode
 * - Showing and closing alert popups
 * - Searching for available table booking times in real-time
 * - Filtering bookings on the staff dashboard
 */

// Run this function immediately so our variables don't mix with other scripts
(function () {
  // Enforce strict rules in JavaScript to prevent silent errors
  "use strict";

  // Helper function to find a single HTML element on the page
  var $ = function (s, r) {
    // Search within 'r' or search the whole document
    return (r || document).querySelector(s);
  };

  // Helper function to find multiple HTML elements and return them as an array
  var $$ = function (s, r) {
    // Convert the NodeList of elements into a standard JavaScript array
    return Array.prototype.slice.call((r || document).querySelectorAll(s));
  };

  // ----------------------------------------------------
  // SECTION 1: THEME TOGGLE (DARK / LIGHT MODE)
  // ----------------------------------------------------

  // Get the highest-level HTML element (<html>)
  var root = document.documentElement;

  // Try reading the user's saved theme from browser storage
  try {
    // Check if the user previously selected a theme
    var saved = localStorage.getItem("tbs-theme");
    // If a saved theme exists, apply it to the HTML tag
    if (saved) root.setAttribute("data-theme", saved);
  } catch (e) {
    // Ignore any browser storage errors (e.g. private browsing mode)
  }

  // Find the dark mode toggle button in the navigation bar
  var toggle = $("#theme-toggle");

  // If the toggle button exists on this page
  if (toggle) {
    // Listen for mouse clicks on the toggle button
    toggle.addEventListener("click", function () {
      // Check if dark mode is currently active or preferred by system
      var dark = root.getAttribute("data-theme") === "dark" ||
        (!root.getAttribute("data-theme") && window.matchMedia("(prefers-color-scheme: dark)").matches);

      // If it's dark, switch to light; otherwise switch to dark
      var next = dark ? "light" : "dark";

      // Update the theme attribute on the <html> tag
      root.setAttribute("data-theme", next);

      // Save the new choice in local storage so it persists on reload
      try {
        localStorage.setItem("tbs-theme", next);
      } catch (e) { }
    });
  }

  // ----------------------------------------------------
  // SECTION 2: FLASH NOTIFICATION MESSAGES
  // ----------------------------------------------------

  // Loop through every message box with the data-flash attribute
  $$("[data-flash]").forEach(function (el) {
    // Create a new HTML button element
    var close = document.createElement("button");
    // Set button type to normal button
    close.type = "button";
    // Add CSS class for styling the close button
    close.className = "flash-close";
    // Add an accessible label for screen readers
    close.setAttribute("aria-label", "Dismiss message");
    // Set the button text to a multiplication 'x' symbol
    close.textContent = "×";

    // When clicked, remove this message box from the screen
    close.addEventListener("click", function () {
      el.remove();
    });

    // Add the close button into the message box
    el.appendChild(close);

    // If it is a green success message (has 'ok' class)
    if (el.classList.contains("ok")) {
      // Wait 6 seconds before starting the fade-out effect
      setTimeout(function () {
        // Add fade CSS class
        el.classList.add("fade");
        // Wait 400 milliseconds for animation to finish, then delete element
        setTimeout(function () {
          el.remove();
        }, 400);
      }, 6000);
    }
  });

  // ----------------------------------------------------
  // SECTION 3: CONFIRM POPUP BEFORE RISKY ACTIONS
  // ----------------------------------------------------

  // Listen for all form submit events on the page
  document.addEventListener("submit", function (ev) {
    // Check if the form has a confirmation message attribute
    var msg = ev.target.getAttribute && ev.target.getAttribute("data-confirm");
    // If a message exists and user clicks 'Cancel' on the popup
    if (msg && !window.confirm(msg)) {
      // Stop the form from submitting
      ev.preventDefault();
    }
  });

  // ----------------------------------------------------
  // SECTION 4: PREVENT ACCIDENTAL DOUBLE CLICKS ON FORMS
  // ----------------------------------------------------

  // Find all forms that should only submit once
  $$("form[data-once]").forEach(function (f) {
    // When the form is submitted
    f.addEventListener("submit", function (ev) {
      // If validation failed and stopped the form, don't do anything
      if (ev.defaultPrevented) return;

      // Find the submit button inside the form
      var b = $("button[type=submit]", f);
      // If the button exists
      if (b) {
        // Disable the button to block second clicks
        b.disabled = true;
        // Change text to show something is happening
        b.textContent = "Please wait…";
      }
    });
  });

  // ----------------------------------------------------
  // SECTION 5: LIVE CHARACTER COUNTER FOR INPUTS
  // ----------------------------------------------------

  // Find any input field with a data-counter attribute
  $$("[data-counter]").forEach(function (input) {
    // Read the maximum allowed characters from the attribute
    var max = parseInt(input.getAttribute("data-counter"), 10);
    // Create a new paragraph element to display the count
    var out = document.createElement("p");
    // Add CSS classes for styling
    out.className = "hint counter";
    // Put the counter right under the input field
    input.parentNode.appendChild(out);

    // Function to calculate and update current length
    var update = function () {
      // Show: current length / max allowed (e.g. 15 / 100)
      out.textContent = input.value.length + " / " + max;
    };

    // Update whenever the user types or deletes text
    input.addEventListener("input", update);
    // Run once on load to show initial count
    update();
  });

  // ----------------------------------------------------
  // SECTION 6: INLINE EMAIL FORMAT VALIDATION
  // ----------------------------------------------------

  // Find the email input on the guest booking form
  var email = $("#email[type=email]");
  // Make sure both the email field and the booking form exist
  if (email && $("form[data-once]")) {
    // Create a paragraph to hold the error text
    var note = document.createElement("p");
    // Add the error styling class
    note.className = "error";
    // Hide the error initially
    note.hidden = true;
    // Put the error text under the email input
    email.parentNode.appendChild(note);

    // Check validity when the user leaves the input field
    email.addEventListener("blur", function () {
      // Regex pattern to check basic email shape (user@domain.ext)
      var bad = email.value && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email.value);
      // Show the note if invalid, hide if valid
      note.hidden = !bad;
      // Set the error message text
      note.textContent = bad ? "That does not look like an e-mail address." : "";
      // Update accessibility attribute for screen readers
      email.setAttribute("aria-invalid", bad ? "true" : "false");
    });
  }

  // ----------------------------------------------------
  // SECTION 7: LIVE BOOKING TIME AVAILABILITY
  // ----------------------------------------------------

  // Find the booking search form
  var search = $("#search");
  // Only proceed if the search form exists and browser supports fetch
  if (search && window.fetch) {
    // Find the date input
    var date = $("#date", search);
    // Find the party size input
    var party = $("#party", search);
    // Find the results container div
    var results = $("#results");
    // Variable to hold the debounce timer
    var timer;
    // Sequence number to prevent out-of-order search responses
    var seq = 0;

    // Helper function to turn a Date object into YYYY-MM-DD
    var iso = function (d) {
      // Returns year-month-day with two digits for month and day
      return d.getFullYear() + "-" + ("0" + (d.getMonth() + 1)).slice(-2) + "-" + ("0" + d.getDate()).slice(-2);
    };

    // Helper function to turn YYYY-MM-DD into readable English (e.g. Friday, 28 November)
    var longDate = function (s) {
      // Split year, month, and day
      var p = s.split("-");
      // Create a date and format in British English
      return new Date(+p[0], +p[1] - 1, +p[2]).toLocaleDateString("en-GB", {
        weekday: "long",
        day: "numeric",
        month: "long",
        year: "numeric"
      });
    };

    // Function to draw available time buttons on the webpage
    var render = function (data) {
      // Clear out any old results or messages
      results.textContent = "";

      // If available times were returned by the server
      if (data.times && data.times.length) {
        // Create an H2 header
        var h = document.createElement("h2");
        // Set header title
        h.textContent = "Available times on " + longDate(date.value);
        // Add header to results
        results.appendChild(h);

        // Create an unordered list
        var ul = document.createElement("ul");
        // Add CSS class for grid layout
        ul.className = "times";

        // Loop over each available time slot
        data.times.forEach(function (t) {
          // Create list item and link
          var li = document.createElement("li");
          var a = document.createElement("a");
          // Display the time text (e.g. 18:30)
          a.textContent = t;
          // Build link URL to the booking details page with chosen date and party
          a.href = search.getAttribute("data-details") + "?date=" + encodeURIComponent(date.value) + "&party=" + encodeURIComponent(party.value) + "&start=" + encodeURIComponent(t);
          // Put link inside list item
          li.appendChild(a);
          // Put list item inside list
          ul.appendChild(li);
        });

        // Add the whole list to the results section
        results.appendChild(ul);
      } else {
        // If no times are available, show a notice
        var p = document.createElement("p");
        // Style as a notification
        p.className = "notice";
        // Mark role for accessibility
        p.setAttribute("role", "status");
        // Set message from server or default text
        p.textContent = data.message || "No times found.";
        // Add paragraph to results
        results.appendChild(p);
      }
    };

    // Function to send search request to the backend server
    var load = function () {
      // Stop if date or party size is empty
      if (!date.value || !party.value) return;

      // Increment sequence number for this request
      var mine = ++seq;
      // Add loading spinner class
      results.classList.add("loading");

      // Send GET request to the availability API
      fetch(search.getAttribute("data-api") + "?date=" + encodeURIComponent(date.value) + "&party=" + encodeURIComponent(party.value), {
        headers: { Accept: "application/json" }
      })
        // Parse the response JSON
        .then(function (r) { return r.json(); })
        // Process data
        .then(function (d) {
          // Only show results if this is the newest search request
          if (mine === seq) {
            // Draw results on screen
            render(d);
            // Remove loading spinner
            results.classList.remove("loading");
            // Update browser URL query without reloading
            history.replaceState(null, "", "?date=" + date.value + "&party=" + party.value);
          }
        })
        // If request fails
        .catch(function () {
          // Remove loading spinner
          results.classList.remove("loading");
        });
    };

    // Wait 250 milliseconds after typing stops before sending search
    var later = function () {
      // Reset any active timer
      clearTimeout(timer);
      // Schedule the search
      timer = setTimeout(load, 250);
    };

    // When the user submits the search form
    search.addEventListener("submit", function (ev) {
      // Stop normal page reload
      ev.preventDefault();
      // Load times directly
      load();
    });

    // When the user changes the calendar date
    date.addEventListener("change", load);
    // When the user changes the party size number
    party.addEventListener("input", later);

    // Quick plus and minus buttons for party size
    $$("[data-step]", search).forEach(function (b) {
      // When + or - is clicked
      b.addEventListener("click", function () {
        // Calculate new value between 1 and 50
        var v = Math.max(1, Math.min(50, (parseInt(party.value, 10) || 1) + parseInt(b.getAttribute("data-step"), 10)));
        // Set the input field value
        party.value = v;
        // Trigger live search
        later();
      });
    });

    // Quick date shortcut buttons (e.g. Today, Tomorrow)
    $$("[data-days]", search).forEach(function (b) {
      // When shortcut button is clicked
      b.addEventListener("click", function () {
        // Create new date
        var d = new Date();
        // Add number of days specified by the button
        d.setDate(d.getDate() + parseInt(b.getAttribute("data-days"), 10));
        // Don't allow selecting dates before minimum allowed date
        if (date.min && iso(d) < date.min) return;
        // Set the date input value in YYYY-MM-DD
        date.value = iso(d);
        // Fetch available slots
        load();
      });
    });

    // Automatically load times if values are already filled in on page open
    if (!$$("#results .times a").length && date.value && party.value && !$("#results .notice")) {
      load();
    }
  }

  // ----------------------------------------------------
  // SECTION 8: STAFF DASHBOARD BOOKING LIST FILTERS
  // ----------------------------------------------------

  // Find the staff bookings table
  var table = $("#day-table");
  // If the dashboard table is present on this page
  if (table) {
    // Find all booking rows in the table
    var rows = $$("[data-row]", table);
    // Find the text search input
    var filter = $("#day-filter");
    // Find the label showing how many bookings are displayed
    var count = $("#day-count");
    // Current status filter (empty means show all)
    var status = "";

    // Function to filter rows by name and status
    var apply = function () {
      // Convert search query to lowercase
      var q = (filter.value || "").toLowerCase();
      // Counter for visible bookings
      var shown = 0;

      // Loop through every table row
      rows.forEach(function (tr) {
        // Check if row matches both status filter and search text
        var ok = (!status || tr.getAttribute("data-status") === status) && (!q || tr.textContent.toLowerCase().indexOf(q) !== -1);
        // Hide row if it doesn't match
        tr.hidden = !ok;
        // Count row if visible
        if (ok) shown++;
      });

      // Update count text (e.g. "5 of 12 shown")
      count.textContent = rows.length ? shown + " of " + rows.length + " shown" : "";
    };

    // Filter table in real-time when host types a name
    filter.addEventListener("input", apply);

    // Status filter buttons (All, Booked, Seated, Arrived, No-show)
    $$("#day-tools [data-status]").forEach(function (chip) {
      // When a filter button is clicked
      chip.addEventListener("click", function () {
        // Remove active class from all buttons
        $$("#day-tools [data-status]").forEach(function (c) {
          c.classList.remove("on");
        });
        // Add active class to clicked button
        chip.classList.add("on");
        // Save the chosen status
        status = chip.getAttribute("data-status");
        // Apply filter to table rows
        apply();
      });
    });

    // Optional 60-second auto-refresh checkbox for host desk
    var auto = $("#auto-refresh");
    var tick;

    // Check if auto-refresh was previously enabled
    try {
      auto.checked = sessionStorage.getItem("tbs-auto") === "1";
    } catch (e) { }

    // Setup or stop the 60-second timer
    var arm = function () {
      // Clear any running interval
      clearInterval(tick);
      // Save state to session storage
      try {
        sessionStorage.setItem("tbs-auto", auto.checked ? "1" : "0");
      } catch (e) { }

      // If auto-refresh is turned on
      if (auto.checked) {
        // Set up 60-second refresh timer
        tick = setInterval(function () {
          // Only refresh if browser tab is visible and host isn't currently typing
          if (!document.hidden && document.activeElement.tagName !== "INPUT") {
            // Reload page to fetch new bookings
            location.reload();
          }
        }, 60000);
      }
    };

    // When the auto-refresh checkbox is toggled
    auto.addEventListener("change", arm);
    // Start auto-refresh if checked
    arm();
    // Run filter on initial page load
    apply();
  }

  // ----------------------------------------------------
  // SECTION 9: MANAGER SETUP NAVIGATION HIGHLIGHTING
  // ----------------------------------------------------

  // Find jump links on manager setup page
  var jump = $$("#setup-jump a");
  // Only run if links exist and browser supports IntersectionObserver
  if (jump.length && "IntersectionObserver" in window) {
    // Map of section IDs to link elements
    var map = {};
    // Store each link by target section ID
    jump.forEach(function (a) {
      map[a.getAttribute("href").slice(1)] = a;
    });

    // Create observer to watch which section is currently on screen
    var io = new IntersectionObserver(function (entries) {
      // Loop over watched sections
      entries.forEach(function (e) {
        // If this section is scrolled into view
        if (e.isIntersecting) {
          // Remove active highlight from all links
          jump.forEach(function (a) { a.classList.remove("on"); });
          // Highlight link for the current section
          map[e.target.id].classList.add("on");
        }
      });
    }, { rootMargin: "-20% 0px -70% 0px" });

    // Start watching each section element on the setup page
    Object.keys(map).forEach(function (id) {
      // Find element by ID
      var el = document.getElementById(id);
      // Observe element if found
      if (el) io.observe(el);
    });
  }

  // Close the immediately-invoked function
})();