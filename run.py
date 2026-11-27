"""
This file starts the website on your computer while you are working on it.

When you run 'python run.py' in the terminal:
1. It opens the website locally at http://127.0.0.1:5000.
2. It starts a background timer to send out reminder emails.
"""
# Tool to read settings like port number and host address
import os

# Import the functions to create the app and start the email timer
from tbs import create_app, start_scheduler

# Create the website application
app = create_app()

# Only run this if the file is started directly from the terminal
if __name__ == "__main__":
    # Check if debug mode is enabled
    debug = os.environ.get("TBS_DEBUG", "0") == "1"
    # Make sure the email timer starts only once so emails aren't sent twice
    if not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        # Start the background timer for reminder emails
        start_scheduler(app)
    # Start the local website server
    app.run(host=os.environ.get("TBS_HOST", "127.0.0.1"), port=int(os.environ.get("TBS_PORT", "5000")), debug=debug)