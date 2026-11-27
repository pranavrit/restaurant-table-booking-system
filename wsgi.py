"""
This file is used to run the website on a real online server.

Unlike run.py (which is for local testing on your laptop), this file is
given to a production web server (like Gunicorn) to serve real visitors on the internet.
"""
# Import the functions to create the app and start the email timer
from tbs import create_app, start_scheduler

# Create the website application
app = create_app()
# Start the background timer to send reminder emails
start_scheduler(app)