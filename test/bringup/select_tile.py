from ttboard.demoboard import DemoBoard

def select_project(project_name):
    # Retrieve the active DemoBoard instance
    tt = DemoBoard.get()
    
    try:
        # Dynamically get the project from the shuttle object
        project = getattr(tt.shuttle, project_name)
        
        # Enable the selected project
        project.enable()
        print(f"Success: '{project_name}' is now active and ready for testing.")
        
    except AttributeError:
        print(f"Error: Could not find project '{project_name}' on this shuttle.")

# --- Example Usage ---
# Replace 'tt_um_your_project' with your actual module name
target_project = "tt_um_uart_spi" 

# Execute the selection
select_project(target_project)